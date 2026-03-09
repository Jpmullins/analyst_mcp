FROM node:24-alpine AS build

WORKDIR /app
COPY apps/ui-web/package.json ./package.json
COPY apps/ui-web/tsconfig.json ./tsconfig.json
COPY apps/ui-web/vite.config.ts ./vite.config.ts
COPY apps/ui-web/index.html ./index.html
COPY apps/ui-web/src ./src

RUN npm install
RUN npm run build

FROM nginx:1.29-alpine

COPY apps/ui-web/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist /usr/share/nginx/html

