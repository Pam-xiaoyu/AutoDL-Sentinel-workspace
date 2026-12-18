"""训练工作台：经 SSH 查看云端训练任务、文件与结果回传。

与 AutoDL Sentinel 的抢卡功能共用同一个本地服务：Sentinel 负责登录 AutoDL 并拿到
实例的 SSH 信息，这里用其中的 ssh_command / root_password 自动连接，不需要再手输
账号密码。
"""
