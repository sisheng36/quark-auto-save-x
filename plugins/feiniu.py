"""飞牛影视（fnOS trim.media）配置载体

本插件只负责在「插件设置」中渲染配置项，实际拉库/匹配逻辑在
app/sdk/feiniu_service.py 中，由 Web 服务的定时任务与 API 调用。
"""


class Feiniu:
    default_config = {
        "url": "",       # 飞牛影视服务器地址，如 http://192.168.1.100:5666
        "username": "",  # fnOS 账号用户名
        "password": "",  # fnOS 账号密码
    }
    is_active = False

    def __init__(self, **kwargs):
        for key, default in self.default_config.items():
            setattr(self, key, kwargs.get(key, default))
