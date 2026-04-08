#!/bin/bash
cd /Users/mitchelljohns/GitHub/substack_archive
python3 -u download.py --subscriptions "https://substack.com/@mj97/reads" --yes 2>&1 | tee download_progress.log
