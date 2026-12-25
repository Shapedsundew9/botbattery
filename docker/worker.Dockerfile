# The image of one worker and of its checks. Build it with an empty context:
#   docker build --label botbattery.run=1 --tag botbattery-worker - < docker/worker.Dockerfile
# It holds no secret: a token reaches a container only at "docker run".
FROM node:22-bookworm-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e AS packages

# The adapter brings its own copy of Claude Code. CLAUDE_CODE_EXECUTABLE points at the
# pinned one, so that copy is removed.
RUN npm install --global @agentclientprotocol/claude-agent-acp@0.119.2 \
    && npm install --global @anthropic-ai/claude-code@2.1.358 \
    && rm -rf /usr/local/lib/node_modules/@agentclientprotocol/claude-agent-acp/node_modules/@anthropic-ai/claude-agent-sdk-linux-* \
    && rm -rf /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/corepack

FROM python:3.14-slim-bookworm@sha256:4d84f2ac464feeb211ba2fdc3e8766446938404b01ab71b16171404119d20b85

LABEL botbattery.run=1

RUN apt-get update \
    && apt-get install --yes --no-install-recommends ca-certificates git \
    && rm -rf /var/lib/apt/lists/*

# For the checks of this repository, which have no network: the versions of `.venv`.
RUN pip install --no-cache-dir pydantic==2.14.4 pydantic_core==2.50.5 annotated-types==0.8.0 \
    typing-inspection==0.4.5 typing_extensions==4.16.0 agent-client-protocol==1.1.0 \
    && python -c "import acp"

COPY --from=packages /usr/local/bin/node /usr/local/bin/node
COPY --from=packages /usr/local/lib/node_modules /usr/local/lib/node_modules

RUN ln -s ../lib/node_modules/@agentclientprotocol/claude-agent-acp/dist/index.js /usr/local/bin/claude-agent-acp \
    && ln -s ../lib/node_modules/@anthropic-ai/claude-code/bin/claude.exe /usr/local/bin/claude \
    && useradd --uid 1000 --user-group --create-home worker \
    && find / -xdev -perm /6000 \( -type f -o -type d \) -exec chmod a-s {} + \
    && claude --version \
    && test -x /usr/local/bin/claude-agent-acp

USER worker
ENV HOME=/home/worker \
    CLAUDE_CODE_EXECUTABLE=/usr/local/bin/claude
WORKDIR /work
CMD ["claude-agent-acp"]
