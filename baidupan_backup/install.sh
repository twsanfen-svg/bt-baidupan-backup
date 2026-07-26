#!/bin/bash
# 宝塔面板「百度网盘同步备份」插件 安装/卸载脚本
PLUGIN_NAME=baidupan_backup
PANEL_PATH=/www/server/panel
PLUGIN_PATH=${PANEL_PATH}/plugin/${PLUGIN_NAME}
CRON_FILE=/etc/cron.d/${PLUGIN_NAME}
install_tmp='/tmp/bt_baidupan_backup.pl'

# 宝塔自带的 python / pip
BT_PY=$(ls ${PANEL_PATH}/pyenv/bin/python3 2>/dev/null || ls ${PANEL_PATH}/pyenv/bin/python 2>/dev/null)
BT_PIP="${PANEL_PATH}/pyenv/bin/pip"

Install()
{
    echo '正在安装 百度网盘同步备份 插件...'
    mkdir -p ${PLUGIN_PATH}/logs
    mkdir -p ${PLUGIN_PATH}/data

    # 依赖：requests（宝塔环境一般已自带，缺失时补装）
    if [ -f "${BT_PIP}" ]; then
        ${BT_PIP} install requests >/dev/null 2>&1
    fi

    chmod -R 755 ${PLUGIN_PATH}
    echo 'True' > ${install_tmp}
    echo '安装完成'
}

Uninstall()
{
    echo '正在卸载 百度网盘同步备份 插件...'
    # 移除定时任务
    rm -f ${CRON_FILE}
    # 保留 data 目录（含授权信息与同步清单），如需彻底清除请手动删除 ${PLUGIN_PATH}
    echo 'True' > ${install_tmp}
    echo '卸载完成'
}

action=$1
if [ "${action}" == 'install' ]; then
    Install
elif [ "${action}" == 'uninstall' ]; then
    Uninstall
fi
