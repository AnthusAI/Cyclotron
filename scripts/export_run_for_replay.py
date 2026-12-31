"""Copy one standing run out of the lab's bucket, reading only, so that retrains of it can be replayed locally.

    AWS_PROFILE=cyclotron-production python scripts/export_run_for_replay.py \
        --account <account scope id> --run <run id> --directory <export directory>

The export holds article text and editors' comments. Keep it outside the repository.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts/dev"))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--account", required=True, help="the account scope id that owns the run")
    parser.add_argument("--run", required=True)
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args(argv)

    import boto3
    from botocore.config import Config
    from lab_criteria import AWS_ACCOUNT, BUCKET

    from decision_flywheel.run_export import ReadOnlyHostedStores, export_run

    client = boto3.client("s3", region_name="us-east-1", config=Config(max_pool_connections=32))
    stores = ReadOnlyHostedStores(client, BUCKET, AWS_ACCOUNT)
    print(json.dumps(export_run(stores, args.account, args.run, args.directory), indent=1))


if __name__ == "__main__":
    main()
