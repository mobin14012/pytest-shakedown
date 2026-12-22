# Every project runs inside a throwaway container of this image.
FROM python:3.12
RUN pip install --no-cache-dir uv && useradd -m runner && mkdir /cache && chown runner /cache
COPY . /opt/shakedown
RUN pip install --no-cache-dir /opt/shakedown
COPY benchmark/dataset/case.py /opt/case.py
USER runner
ENV UV_CACHE_DIR=/cache UV_PYTHON_PREFERENCE=only-managed UV_LINK_MODE=copy
RUN uv python install 3.8
WORKDIR /home/runner
ENTRYPOINT ["python", "/opt/case.py"]
