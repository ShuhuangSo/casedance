import json
from datetime import datetime

from django.conf import settings


# mb_token.json 路径（马帮ERP会话cookie，运行时可经 /mb/update_cookie/ 更新，不入库）
def mb_token_path():
    return settings.BASE_DIR / 'mb_token.json'


# 读取mb token配置
def load_config():
    with open(mb_token_path(), 'r') as f:
        return json.load(f)


# 写入mb token配置
def save_config(config):
    with open(mb_token_path(), 'w') as f:
        json.dump(config, f, indent=4)


# 更新cookie值
def update_cookie(c_value):
    config = load_config()
    config['cookie'] = c_value
    config['update_time'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    save_config(config)
    return config
