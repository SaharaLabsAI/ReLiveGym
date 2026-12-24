# The grader image: code only. The truth (labels.jsonl, truth.json) is the artifact grader/grader.yaml declares, which
# `rgym grade` binds read-only at /artifacts/truth/labels at grade time.
# The base: Python 3.12, slim, pinned by the digest of its multi-architecture index.
ARG PYTHON_IMAGE=python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
FROM ${PYTHON_IMAGE}
COPY grader.py /grader/grader.py
ENTRYPOINT ["python", "/grader/grader.py"]
