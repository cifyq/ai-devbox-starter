# syntax=docker/dockerfile:1
FROM python:3.13-alpine

RUN apk add --no-cache docker-cli
WORKDIR /opt/studio
COPY studio/runner/broker.py studio/runner/common.py studio/runner/contracts.py studio/runner/accounts.py studio/runner/account_login.py studio/runner/packages.py studio/runner/services.py ./
EXPOSE 8090
ENTRYPOINT ["python", "-B", "/opt/studio/broker.py"]
