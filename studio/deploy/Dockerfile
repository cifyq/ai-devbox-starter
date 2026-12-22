# syntax=docker/dockerfile:1
FROM node:24-bookworm-slim@sha256:f3690d9da7fcdea20facb2f14f08cbd0f6e442164d8b4bae44f11e850597b48f AS web
WORKDIR /src/web
COPY studio/web/package.json studio/web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY studio/web/ ./
RUN npm run build

FROM mcr.microsoft.com/dotnet/sdk:10.0@sha256:aff8e56307cc2389d1b07d60a2d9512402361d445be6e24630e1edf89ae50bcd AS build
WORKDIR /src
COPY studio/engine/ ./engine/
COPY studio/server/ ./server/
RUN dotnet restore server/Studio.Server.csproj --locked-mode \
    && dotnet publish server/Studio.Server.csproj --no-restore -c Release -o /out

FROM mcr.microsoft.com/dotnet/aspnet:10.0@sha256:e4f02c02f087efd118ac2d279306df7ef2c686945dd9e42e53a5666564830cd7
WORKDIR /app
COPY --from=build /out/ ./
COPY --from=web /src/web/dist/ ./wwwroot/
COPY --chmod=755 studio/deploy/healthcheck.sh ./
USER 1654
EXPOSE 8080
ENTRYPOINT ["dotnet", "Studio.Server.dll"]
