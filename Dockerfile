FROM python:3.12-slim
RUN pip install --no-cache-dir Pillow
WORKDIR /app
COPY library_core.py design_server.py web_ui.html app_icon.png ./
ENV DESIGN_BROWSER_HOME=/data LIBRARY_FOLDER=/library LIBRARY_HOST=0.0.0.0 LIBRARY_PORT=8765 PYTHONUNBUFFERED=1
VOLUME ["/data"]
EXPOSE 8765
CMD ["python", "design_server.py"]
