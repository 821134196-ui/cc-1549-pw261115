"""引擎统一异常类型。"""


class DefaultDBError(Exception):
    """所有 defaultdb 错误的基类。"""


class NotFoundError(DefaultDBError):
    """表 / 列 / 行不存在。"""


class SchemaError(DefaultDBError):
    """DDL 定义非法或列类型不匹配。"""


class ConstraintError(DefaultDBError):
    """违反 NOT NULL 等约束。"""
