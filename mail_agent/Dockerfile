FROM python:3.12-slim
WORKDIR /app
COPY mail_agent/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt && useradd --uid 10001 --create-home mailbot
COPY mail_agent ./mail_agent
RUN mkdir /state && chown mailbot:mailbot /state
USER mailbot
ENV MAIL_STATE_PATH=/state/state.enc MAIL_LOCK_PATH=/state/process.lock PYTHONUNBUFFERED=1
VOLUME ["/state"]
ENTRYPOINT ["python", "-m", "mail_agent"]
