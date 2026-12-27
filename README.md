# Project-of-Cloud-Computing

大学生租房多智能体系统 · 云计算课程项目

目前可以离线检查教学样例及角色名称。智能体推理、调度和真实预约尚未接入。

## 本地运行

在仓库根目录使用 Python 运行。建议 Python 3.11 或 3.12，以下命令只用标准库。

~~~powershell
py -m rental
py -m unittest discover -s tests -v
~~~

当前演示数据包含 8 套房源、8 份租约和 3 个看房时段。入口只读取本地文件。

## 目录与开发约定

| 路径 | 用途 |
| --- | --- |
| rental/__main__.py | 离线数据检查入口 |
| rental/agents/ | 四个角色的名称和通用调用接口，具体角色按需添加 |
| rental/adapters/demo.py | 读取 docs 下的原始 CSV 和 JSON，检查房源、条款及时段关联。CSV 字段保留字符串 |
| tests/ | 样例读取与角色协议一致性测试 |
| docs/ | [设计总览](docs/README.md)、原始样例、通信协议及交互原型 |

后续按[架构规划](docs/02-系统架构与接口/README.md)在 rental 下逐步增加 tools、orchestration、booking、store 和 views。每个模块随首个功能及其测试一起加入。

[协议联调校验](docs/12-智能体接口与协作协议/06-联调样例/README.md)另需安装 jsonschema，独立于上述基础测试。
