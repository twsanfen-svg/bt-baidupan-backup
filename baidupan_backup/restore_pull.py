
"""Pull an encrypted Baidu backup into a private local recovery directory."""
import datetime
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath
from urllib.parse import urljoin, urlsplit

import requests

import store
from baidu_api import BaiduPanClient, XPAN_FILE


ROOT = Path('/var/backups/baiduvps-netdisk/restores')
STAMP = re.compile(r'[0-9]{8}-[0-9]{6}-CST')
FILES = {
    'website': ('website.tar.gz.gpg',),
    'database': ('database.sql.gz.gpg',),
    'all': ('website.tar.gz.gpg', 'database.sql.gz.gpg'),
}
METADATA = ('manifest.json', 'SHA256SUMS')
FILE_NAMES = set(FILES['all'] + METADATA)
PROGRESS_STEP = 4 * 1024 * 1024
MIB = 1024 * 1024
BAIDU_DOMAINS = ('baidu.com', 'baidupcs.com', 'baidubce.com')


class PullError(Exception):
    pass


def _timestamp(value):
    if not STAMP.fullmatch(value):
        return False
    try:
        datetime.datetime.strptime(value, '%Y%m%d-%H%M%S-CST')
    except ValueError:
        return False
    return True


def _roots(config):
    roots = set()
    for task in config.get('tasks', []):
        remote = task.get('remote_dir', '')
        if not isinstance(remote, str) or any(ord(char) < 32 for char in remote):
            continue
        path = PurePosixPath(remote)
        if (len(path.parts) >= 5 and path.parts[:2] == ('/', 'apps')
                and '..' not in path.parts and _timestamp(path.name)):
            roots.add(str(path.parent))
    return roots


def _check_snapshot(config, snapshot, selection):
    if selection not in FILES or not isinstance(snapshot, str) or len(snapshot) > 512:
        raise PullError('请选择有效的备份日期和下载范围。')
    parts = snapshot.rsplit('/', 1)
    if len(parts) != 2 or parts[0] not in _roots(config) or not _timestamp(parts[1]):
        raise PullError('只能拉取当前备份任务目录下的历史快照。')
    origin = hashlib.sha256(parts[0].encode('utf-8')).hexdigest()[:12]
    return '{}-{}-{}'.format(parts[1], selection, origin)


def _client(config):
    if not config.get('access_token'):
        raise PullError('请先完成百度网盘授权。')
    return BaiduPanClient(config['app_key'], config['secret_key'], config['access_token'],
                          config['refresh_token'], config['token_expire'],
                          on_token_refreshed=lambda values: store.update_config(**values))


def _file_list(client, directory):
    offset = 0
    while True:
        client.ensure_token()
        response = client.session.get(
            XPAN_FILE, params={'method': 'list', 'dir': directory, 'start': offset,
                               'limit': 1000, 'access_token': client.access_token},
            allow_redirects=False, timeout=20)
        response.raise_for_status()
        data = response.json()
        if data.get('errno', 0):
            raise PullError('网盘目录读取失败（错误码 {}）。'.format(data['errno']))
        batch = data.get('list', [])
        for item in batch:
            yield item
        if len(batch) < 1000:
            return
        offset += len(batch)


def list_snapshots(config):
    client = _client(config)
    snapshots = []
    for root in sorted(_roots(config)):
        for item in _file_list(client, root):
            path = item.get('path', '')
            parent, _, stamp = path.rpartition('/')
            if item.get('isdir') == 1 and parent == root and _timestamp(stamp):
                snapshots.append({'path': path, 'stamp': stamp, 'root': root})
    return sorted(snapshots, key=lambda item: item['stamp'], reverse=True)


def _metadata(client, snapshot, names):
    wanted = {snapshot + '/' + name for name in names}
    entries = {item['path']: item for item in _file_list(client, snapshot)
               if item.get('path') in wanted and item.get('isdir') == 0}
    if set(entries) != wanted:
        raise PullError('该快照不完整，缺少所选备份包或校验文件。')
    return {name: entries[snapshot + '/' + name] for name in names}


def _download_url(client, metadata):
    client.ensure_token()
    response = client.session.get(
        'https://pan.baidu.com/rest/2.0/xpan/multimedia',
        params={'method': 'filemetas', 'dlink': 1,
                'fsids': json.dumps([int(metadata['fs_id'])]),
                'access_token': client.access_token}, allow_redirects=False, timeout=20)
    response.raise_for_status()
    data = response.json()
    if data.get('errno', 0) or not data.get('list'):
        raise PullError('无法取得授权的网盘下载地址。')
    info = data['list'][0]
    if (int(info['fs_id']) != int(metadata['fs_id']) or info['path'] != metadata['path']
            or int(info['size']) != int(metadata['size']) or not info.get('dlink')):
        raise PullError('网盘文件元数据已改变，请刷新后重试。')
    return info['dlink']


def _open_download(client, url, offset):
    params = {'access_token': client.access_token}
    headers = {'User-Agent': 'pan.baidu.com'}
    if offset:
        headers['Range'] = 'bytes={}-'.format(offset)
    for _ in range(6):
        parts = urlsplit(url)
        host = parts.hostname or ''
        if (parts.scheme not in ('http', 'https') or parts.username is not None
                or parts.port not in (None, 443)
                or not any(host == d or host.endswith('.' + d) for d in BAIDU_DOMAINS)):
            raise PullError('下载地址超出已授权的百度网盘域名。')
        url = parts._replace(scheme='https').geturl()
        response = client.session.get(url, params=params, headers=headers, stream=True,
                                      allow_redirects=False, timeout=(10, 45))
        if not response.is_redirect:
            return response
        with response:
            url = urljoin(url, response.headers['Location'])
        params = None
    raise PullError('百度网盘下载跳转次数过多。')


def _download(client, meta, output, update):
    size = int(meta['size'])
    offset = 0
    signature = hashlib.sha256()
    with output.open('xb') as f:
        for attempt in range(3):
            try:
                with _open_download(client, _download_url(client, meta), offset) as response:
                    if response.status_code == 200:
                        offset = 0
                        signature = hashlib.sha256()
                        f.seek(0)
                        f.truncate()
                    elif (response.status_code != 206 or not response.headers.get(
                            'Content-Range', '').startswith('bytes {}-'.format(offset))):
                        response.raise_for_status()
                        raise PullError('网盘下载范围与请求不一致。')
                    for block in response.iter_content(MIB):
                        if offset + len(block) > size:
                            raise PullError('下载文件超出网盘记录的大小。')
                        previous = offset
                        f.write(block)
                        signature.update(block)
                        offset += len(block)
                        if offset == size or offset // PROGRESS_STEP != previous // PROGRESS_STEP:
                            update(offset)
                if offset == size:
                    return signature.hexdigest()
            except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError):
                if attempt == 2:
                    break
    raise PullError('网盘下载未完成，请重试。')


def _checksums(path):
    digests = {}
    for line in path.read_text(encoding='ascii').splitlines():
        parts = line.split(None, 1)
        if (len(parts) != 2 or not re.fullmatch(r'[0-9a-fA-F]{64}', parts[0])
                or parts[1] not in FILE_NAMES - {'SHA256SUMS'} or parts[1] in digests):
            raise PullError('备份 SHA256SUMS 的格式不正确。')
        digests[parts[1]] = parts[0].lower()
    if set(digests) != FILE_NAMES - {'SHA256SUMS'}:
        raise PullError('备份 SHA256SUMS 缺少必要的校验值。')
    return digests


def _prepare_root(root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = root.stat()
    if root.resolve() != root or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise PullError('恢复目录必须位于受保护的本地路径。')


def _write_status(root, state):
    fd, filename = tempfile.mkstemp(prefix='.status-', dir=str(root))
    with os.fdopen(fd, 'w', encoding='utf-8') as stream:
        json.dump(state, stream, ensure_ascii=False)
    os.replace(filename, str(root / 'status.json'))


def _state(root):
    try:
        with (root / 'status.json').open(encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return {'state': 'idle'}


def status(root=ROOT):
    state = _state(root)
    if state.get('state') == 'running':
        try:
            with (root / 'pull.lock').open() as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                state = _state(root)
                if state.get('state') == 'running':
                    return {'state': 'failed', 'message': '上次拉取中断，请重新开始。'}
        except OSError:
            pass
    return state


def pull(config, snapshot, selection, root=ROOT):
    destination = _check_snapshot(config, snapshot, selection)
    _prepare_root(root)
    final = root / destination
    if os.path.lexists(str(final)):
        raise PullError('本地目录已有同范围的下载：' + str(final))
    client = _client(config)
    names = ('SHA256SUMS', 'manifest.json') + FILES[selection]
    entries = _metadata(client, snapshot, names)
    sizes = {name: int(entries[name]['size']) for name in names}
    max_size = int(config.get('max_file_size') or 0)
    if (any(size <= 0 for size in sizes.values()) or any(sizes[name] > 65536 for name in METADATA)
            or max_size > 0 and any(size > max_size for size in sizes.values())):
        raise PullError('网盘文件大小超出允许范围。')
    total = sum(sizes.values())
    if shutil.disk_usage(str(root)).free < total + 256 * MIB:
        raise PullError('本地剩余空间不足。')

    with tempfile.TemporaryDirectory(prefix='.downloading-', dir=str(root)) as workspace:
        staging = Path(workspace) / 'files'
        staging.mkdir(mode=0o700)
        completed = 0
        expected = {}
        for name in names:
            def update(count):
                _write_status(root, {'state': 'running', 'file': name, 'received': completed + count,
                                     'total': total, 'snapshot': snapshot})
            update(0)
            digest = _download(client, entries[name], staging / name, update)
            if name == 'SHA256SUMS':
                expected = _checksums(staging / name)
            elif digest != expected[name]:
                raise PullError(name + ' 的 SHA-256 校验失败。')
            completed += sizes[name]
        (staging / 'pull-receipt.json').write_text(
            json.dumps({'source': snapshot, 'selection': selection, 'files': names},
                       ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        staging.rename(final)
    _write_status(root, {'state': 'done', 'path': str(final), 'received': total,
                         'total': total, 'snapshot': snapshot, 'message': '下载完成，SHA-256 校验通过。'})


def start(config, snapshot, selection, python, root=ROOT):
    destination = _check_snapshot(config, snapshot, selection)
    if not config.get('access_token'):
        raise PullError('请先完成百度网盘授权。')
    _prepare_root(root)
    with (root / 'pull.lock').open('a+') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise PullError('已有备份正在拉取。')
        if os.path.lexists(str(root / destination)):
            raise PullError('本地已有这个日期及范围的备份。')
        _write_status(root, {'state': 'running', 'snapshot': snapshot})
        try:
            subprocess.Popen([python, '-B', __file__, snapshot, selection],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, pass_fds=(lock.fileno(),),
                             start_new_session=True)
        except OSError:
            _write_status(root, {'state': 'failed', 'message': '无法启动拉取进程。'})
            raise PullError('无法启动拉取进程。')


if __name__ == '__main__':
    os.umask(0o077)
    try:
        pull(store.load_config(), sys.argv[1], sys.argv[2])
    except Exception as error:
        detail = str(error) if isinstance(error, PullError) else '拉取失败，请检查网盘授权、网络或本地空间后重试。'
        _write_status(ROOT, {'state': 'failed', 'message': detail})
        sys.exit(1)
