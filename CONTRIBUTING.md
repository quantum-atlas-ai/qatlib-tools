# 贡献指南

修改共用工具之前，先确认使用它的项目锁定了哪个版本，以及实际怎样调用它。每条命令只做一件事，方便和原生工具组合。各项目自己的规则和验收标准留在各项目里。

提交改动前，请对照[领域词表](GLOSSARY.md)和已接受的[架构决策记录](docs/adr/README.md)。若要调整核心原则，请与维护者确认，并追加注明取代关系的 ADR。

<a id="self-test"></a>

## 与 CI 相同的本地自测

在本工具仓的检出根目录使用 Python 3.12。下面的顺序与 `.github/workflows/ci.yml` 中的 `test` 作业一致：

第一次同步从锁定依赖或本机缓存安装运行与构建依赖，其中包括 Hatchling 的可编辑安装助手 `editables`。冷缓存可能需要访问 PyPI。第二次同步只对当前项目使用刚刚核对过的构建环境，禁止再次联网解析构建依赖。后续仍实际构建源码包、wheel 并独立安装验证。

```bash
export UV_PYTHON=3.12
uv lock --check
uv sync --locked --no-install-project
uv sync --locked --no-build-isolation-package qatlib --offline
uv build --no-build-isolation --python .venv/bin/python --offline
uv run --no-sync python -m pytest -q -rs
version=$(uv run --no-sync cz version --project)
uv run --no-sync python scripts/smoke_wheel.py "dist/qatlib-${version}-py3-none-any.whl" \
  --version "$version" --workdir .wheel-venv-ci
```

成功时，每条命令退出码为 0。`scripts/smoke_wheel.py` 会在独立虚拟环境中安装 wheel，确认仅暴露单一 `qatlib` 入口（不含已退役的旧入口）、校验 `--version` / `--help`、`qatlib docs` 与当前 `README.md` 及 `docs/` 专题逐字节一致，并确认随包交付的 `qatlib docs --skill-path` 指向完整的 `skills/qatlib/SKILL.md`。抽查单篇专题时也可直接比对：

```bash
qatlib docs quickstart | cmp docs/quickstart.md -
```

`.github/workflows/ci.yml` 同时在 `windows-latest` 上运行原生 Windows 单元测试（`Native Windows unit tests`），并将同一份 wheel 交给 Linux Python 3.11、Windows 与 macOS 跑安装冒烟。站点构建由 `.github/workflows/docs-check.yml` 在 PR 上以双 URL 模式校验，Pages 部署规则见[GitHub 工作流](docs/github-ci.md)。

本机没有 `uv` 时，可以在单独的虚拟环境里先构建再测试（不包含 `uv lock --check` 与上面的 wheel 冒烟，具备 `uv` 后需补跑上一组）：

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -e . build pytest hatchling jsonschema
.venv/bin/python -m build
.venv/bin/python -m pytest -q -rs --ignore=tests/migrated_dev/test_migrated_dev_smoke_packages.py
```

先完成构建，再运行测试，这样测试读到的 `dist/` wheel 来自当前工作区。

公开内容检查会识别常见凭据和个人绝对路径。额外的禁用词通过 `QATLIB_HYGIENE_DENYLIST` 逐行传入，比较时忽略大小写；提交前建议用暂存区模式自检：

```bash
QATLIB_HYGIENE_STAGED=1 uv run --no-sync pytest -q tests/test_public_hygiene.py
```

开草稿、写验证记录和对照当前 head 的步骤见[拉取请求](docs/pull-requests.md)。
