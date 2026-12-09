# Многоэтапный production-образ фронтенда berry v2: сборка Vite → раздача через Nginx
# с заголовками безопасности и блокировкой внешнего доступа к /metrics.
FROM node:22-alpine AS builder
WORKDIR /app

RUN corepack enable && corepack prepare pnpm@10 --activate
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
RUN pnpm install --frozen-lockfile

COPY . .
RUN pnpm build

FROM nginx:1.27-alpine AS runtime
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY nginx-tls.conf /etc/nginx/templates/berry-tls.conf
COPY docker-entrypoint-tls.sh /docker-entrypoint.d/40-berry-tls.sh
RUN chmod +x /docker-entrypoint.d/40-berry-tls.sh
COPY --from=builder /app/dist /usr/share/nginx/html

EXPOSE 80 443
CMD ["nginx", "-g", "daemon off;"]
