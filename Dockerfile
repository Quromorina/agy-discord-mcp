# agy-bridge: the Discord side. Holds the bot token (in memory only), talks to
# Discord and to agy-runner over HTTP. It contains no agy binary and never
# starts one.
FROM node:22-bookworm-slim AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci
COPY tsconfig.json ./
COPY src ./src
RUN npm run build && npm prune --omit=dev

FROM node:22-bookworm-slim
ENV NODE_ENV=production
WORKDIR /app
COPY --from=build /app/node_modules ./node_modules
COPY --from=build /app/dist ./dist
COPY package.json ./
# /state is a named volume (queue, per-channel conversation ids). It takes its
# ownership from this directory the first time the volume is used. /inbox and
# /outbox are the two volumes shared with agy-runner (attachments in, files
# out); both images create them owned by uid 1000.
RUN mkdir -p /state /config /inbox /outbox && chown node:node /state /inbox /outbox
USER node
CMD ["node", "dist/cli.js", "bot"]
