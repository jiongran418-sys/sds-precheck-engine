FROM python:3.12-slim

WORKDIR /app

# 固定 PyMuPDF 版本（2026-12-23 与容器实测安装版本一致），提高构建一致性，基础镜像标签仍会更新
RUN pip install --no-cache-dir -i https://mirrors.aliyun.com/pypi/simple/ pymupdf==2.3

EXPOSE 18000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; r=urllib.request.urlopen('http://127.0.0.1:18000/health', timeout=3); assert r.status==200" || exit 1

CMD ["python", "/app/server.py"]
