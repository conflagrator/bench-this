# Pin the runtime the project itself requires AT THE TASK COMMITS, not the newest
# release and not whatever this template shipped with. Read `engines` in
# package.json, `.nvmrc`, `.node-version`, `.tool-versions`, or the language
# equivalent, and change the tag below to match. A project declaring
# `"node": ">=24.12.0"` cannot run on this default at all.
FROM node:22-bookworm

# Preserve the selected harness installation when adapting this image for the
# project. The runner executes as a non-root UID with a temporary HOME, so every
# CLI must resolve from a system path rather than /root or a shell profile.
ARG COPILOT_CLI_VERSION=1.0.73
ARG OPENCODE_VERSION=1.17.18
ARG CLAUDE_CODE_VERSION=2.1.138

# Add what the project's own install needs, not what it needs to build in CI --
# for example `openssl` for Prisma engines, or a toolchain for native modules.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git python3 python3-venv ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && npm install --global "@github/copilot@${COPILOT_CLI_VERSION}" "opencode-ai@${OPENCODE_VERSION}" \
        "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}"

# The official `node` images already ship npm, yarn 1.x, and corepack, so
# installing a package manager that is already present conflicts rather than
# upgrading it:
#     npm error EEXIST: file already exists /usr/local/bin/yarn
# Assert the version the project expects instead of reinstalling it. Delete this
# block if the project does not use yarn, and mirror it for pnpm via corepack.
ARG YARN_VERSION=1.22.22
RUN set -eu; \
    actual="$(yarn --version)"; \
    [ "$actual" = "${YARN_VERSION}" ] || { echo "expected yarn ${YARN_VERSION}, found $actual" >&2; exit 1; }

WORKDIR /workspace
