"""统考选项作答汇总平台：Flask 应用工厂。"""
import os

from flask import Flask


def create_app(test_config=None):
    app = Flask(__name__)
    app.config.from_mapping(
        DATABASE=os.environ.get(
            "APP_DB", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "app.db")
        ),
        # 仅用于演示/测试“更换对照后重算期间，其他卷型补报可先发布”：人为拉长换表重算耗时。
        MAPPING_RECOMPUTE_DELAY_SECONDS=float(os.environ.get("MAPPING_RECOMPUTE_DELAY_SECONDS", "0")),
        MAX_CONTENT_LENGTH=16 * 1024 * 1024,
    )
    if test_config:
        app.config.update(test_config)

    from . import db, routes  # noqa: E402

    db.init_app(app)
    with app.app_context():
        db.init_schema()
    app.register_blueprint(routes.bp)
    return app
