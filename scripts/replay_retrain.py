"""Replay a retrain of an exported run, and write the report the hosted retrain would write. Adopts nothing.

    python scripts/replay_retrain.py --export <export directory> --output <report directory> --cache <cache directory> \
        [--setting CYCLOTRON_RETRAIN_TOGETHER=1 ...] \
        [--maximum-paid-decision-calls N] [--maximum-paid-optimizer-calls N] [--maximum-paid-embedding-calls N] \\
        [--rubric-only-baseline]

With no ceiling of paid calls, only cached answers are used and no credential is needed. Paid calls need
TYPESAFE_API_KEY for decisions and OPENAI_API_KEY for the optimizer and embeddings, from the environment or `.env`.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def setting(text):
    name, separator, value = text.partition("=")
    if not separator or not name.startswith("CYCLOTRON_RETRAIN_"):
        raise argparse.ArgumentTypeError("a setting is CYCLOTRON_RETRAIN_NAME=VALUE")
    return name, value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--export", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--setting", type=setting, action="append", default=[])
    parser.add_argument("--maximum-paid-decision-calls", type=int, default=0)
    parser.add_argument("--maximum-paid-optimizer-calls", type=int, default=0)
    parser.add_argument("--maximum-paid-embedding-calls", type=int, default=0)
    parser.add_argument(
        "--keep-recorded-memory",
        action="store_true",
        help="count only votes the run has not yet learned from, instead of treating every vote as new",
    )
    parser.add_argument(
        "--rubric-only-baseline",
        action="store_true",
        help="also score the decision model with only each output's question and rubric on the frozen held-out votes",
    )
    args = parser.parse_args(argv)
    os.environ.update(dict(args.setting))

    from decision_flywheel.adapters.jev import JevAdapter, JevConfiguration
    from decision_flywheel.offline_replay import replay
    from decision_flywheel.run_export import RUN_FILE

    configuration = JevConfiguration(model=json.loads((args.export / RUN_FILE).read_text())["config"]["decisions_model"])
    model = (
        JevAdapter.from_environment(configuration=configuration)
        if args.maximum_paid_decision_calls
        else JevAdapter(None, configuration=configuration)
    )
    transport = embed = None
    if args.maximum_paid_optimizer_calls or args.maximum_paid_embedding_calls:
        transport, embed = openai_clients(args.maximum_paid_optimizer_calls)
    result = replay(
        args.export,
        args.output,
        args.cache,
        model=model,
        optimizer_transport=transport,
        embed=embed,
        maximum_paid_decision_calls=args.maximum_paid_decision_calls,
        maximum_paid_optimizer_calls=args.maximum_paid_optimizer_calls,
        maximum_paid_embedding_calls=args.maximum_paid_embedding_calls,
        keep_recorded_memory=args.keep_recorded_memory,
        rubric_only_baseline=args.rubric_only_baseline,
    )
    print(json.dumps({"paidCalls": result["paidCalls"], "report": str(args.output / "report.json")}, indent=1))


def openai_clients(maximum_optimizer_calls):
    from dotenv import load_dotenv
    from openai import AsyncOpenAI

    from decision_flywheel.adapters.openai_optimizer import OpenAIOptimizer
    from decision_flywheel.retraining import OPTIMIZER_CALL_SECONDS, OPTIMIZER_MODEL

    load_dotenv(override=False)
    client = AsyncOpenAI(max_retries=0, timeout=OPTIMIZER_CALL_SECONDS)

    async def embed(texts):
        reply = await client.embeddings.create(model="text-embedding-3-small", input=list(texts), dimensions=384)
        return [row.embedding for row in reply.data]

    transport = OpenAIOptimizer(None, model=OPTIMIZER_MODEL, max_calls=max(1, maximum_optimizer_calls), async_client=client)
    return transport, embed


if __name__ == "__main__":
    main()
