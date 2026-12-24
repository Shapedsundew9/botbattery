# The image of one worker, for spike 5. Built with an empty build context.
# It holds no secret: the token reaches a container only at "docker run".
FROM node:22-bookworm-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e

LABEL botbattery.spike=1

RUN apt-get update \
    && apt-get install --yes --no-install-recommends ca-certificates git python3 \
    && rm -rf /var/lib/apt/lists/*

# The adapter brings its own copy of Claude Code (312 MB). CLAUDE_CODE_EXECUTABLE
# points at the pinned one, so that copy is removed. "--omit=optional" does not
# keep it out of a global install.
RUN npm install --global @agentclientprotocol/claude-agent-acp@0.119.2 \
    && npm install --global @anthropic-ai/claude-code@2.1.358 \
    && rm -rf /usr/local/lib/node_modules/@agentclientprotocol/claude-agent-acp/node_modules/@anthropic-ai/claude-agent-sdk-linux-* \
    && npm cache clean --force

# No setuid or setgid programs.
RUN find / -xdev -type f -perm /6000 -exec chmod a-s {} +

# "node" is the user with uid 1000 in the base image.
USER node
ENV HOME=/home/node \
    CLAUDE_CODE_EXECUTABLE=/usr/local/bin/claude
WORKDIR /work
CMD ["claude-agent-acp"]
