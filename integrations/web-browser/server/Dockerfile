FROM mcr.microsoft.com/playwright:v1.58.0-noble

RUN npm install -g @playwright/cli@latest \
    && playwright-cli install-browser chromium \
    && npm cache clean --force

WORKDIR /app
COPY browser_service.py /app/browser_service.py

ENV PYTHONUNBUFFERED=1 \
    BROWSER_HOST=0.0.0.0 \
    BROWSER_PORT=8790 \
    DATA_DIR=/data

EXPOSE 8790
CMD ["python3", "/app/browser_service.py"]
