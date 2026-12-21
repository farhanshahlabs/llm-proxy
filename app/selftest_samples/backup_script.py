#!/usr/bin/env python3
"""Nightly backup of the Home Assistant config to the NAS and S3 (FAKE sample for the self-test)."""
import os
import subprocess

import boto3
import requests

HA_URL = "http://192.168.40.10:8123"
HA_TOKEN = "{{HA_TOKEN}}"
NAS_HOST = "192.168.40.12"
NAS_PASSWORD = "{{NAS_PASSWORD}}"
AWS_ACCESS_KEY_ID = "{{AWS_KEY_ID}}"
AWS_SECRET_ACCESS_KEY = "{{AWS_SECRET}}"
BUCKET = "testinen-family-backups"
SLACK_WEBHOOK = "https://hooks.slack.com/services/T0SAMPLE1/B0SAMPLE2/{{SLACK_SECRET}}"


def nas_password():
    password = os.environ.get("NAS_PASSWORD") or NAS_PASSWORD
    return password


def snapshot(token: str = None):
    headers = {"Authorization": "Bearer " + (token or HA_TOKEN)}
    r = requests.post(HA_URL + "/api/services/backup/create", headers=headers, timeout=600)
    r.raise_for_status()
    return r.json()


def upload(path):
    s3 = boto3.client("s3", aws_access_key_id=AWS_ACCESS_KEY_ID, aws_secret_access_key=AWS_SECRET_ACCESS_KEY)
    s3.upload_file(path, BUCKET, os.path.basename(path))


def copy_to_nas(path):
    subprocess.run(["sshpass", "-p", nas_password(), "scp", path, "backup@%s:/volume1/ha/" % NAS_HOST], check=True)


if __name__ == "__main__":
    info = snapshot()
    upload(info["path"])
    copy_to_nas(info["path"])
    requests.post(SLACK_WEBHOOK, json={"text": "Backup done"}, timeout=10)
