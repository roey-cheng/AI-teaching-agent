"""Lightweight chunk/resolve commands: no parser/model-weight imports."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from .chunk_schema import ChunkConfig
from .common import ImportProblem, atomic_json, read_json


def main(argv=None):
    parser = argparse.ArgumentParser(description="Offline topic parent/child chunks")
    sub = parser.add_subparsers(dest="command", required=True)
    chunk = sub.add_parser("chunk")
    chunk.add_argument("--source", type=Path, default=Path("data/course_materials"))
    chunk.add_argument("--parsed", type=Path, default=Path("data/course_imports/phase1"))
    chunk.add_argument("--audit", type=Path, required=True)
    chunk.add_argument("--repaired", type=Path, required=True)
    chunk.add_argument("--preservation", type=Path)
    chunk.add_argument("--output", type=Path, required=True)
    chunk.add_argument("--tokenizer", type=Path, required=True)
    chunk.add_argument("--config", type=Path)
    chunk.add_argument("--include", action="append", default=[])
    chunk.add_argument(
        "--boundary-state",
        type=Path,
        help="Persistent cache AND 20-request/$0.10 allowance; reuse for sample/full/reruns",
    )
    chunk.add_argument("--pricing", type=Path)
    chunk.add_argument(
        "--allow-model",
        action="store_true",
        help="Use DEEPSEEK_API_KEY in memory; otherwise cache/rules only",
    )
    resolve = sub.add_parser("resolve")
    resolve.add_argument("--bundle", type=Path, required=True)
    resolve.add_argument(
        "--hits",
        type=Path,
        required=True,
        help="JSON list of ranked {child_id,snapshot_id}",
    )
    resolve.add_argument("--snapshot-id", required=True)
    resolve.add_argument("--max-context-tokens", type=int, default=6000)
    resolve.add_argument("--max-parents", type=int, default=4)
    resolve.add_argument("--output", type=Path)
    ready = sub.add_parser("prepare-embedding")
    ready.add_argument("--bundle", type=Path, required=True)
    ready.add_argument("--source", type=Path, default=Path("data/course_materials"))
    ready.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare-embedding":
            from .chunk_readiness import assess_readiness, export_embedding_inputs

            report = assess_readiness(args.bundle, args.source)
            if not report["embedding_ready"]:
                print(
                    json.dumps(
                        {"embedding_ready": False, "summary": report["summary"]},
                        ensure_ascii=False,
                    )
                )
                return 2
            export_embedding_inputs(args.bundle, args.output, args.source)
            print(
                json.dumps(
                    {
                        "embedding_ready": True,
                        "summary": report["summary"],
                        "output": str(args.output),
                        "embeddings_generated": False,
                    },
                    ensure_ascii=False,
                )
            )
            return 0
        if args.command == "resolve":
            from .chunk_resolve import ParentResolver

            result = ParentResolver(args.bundle).resolve_parents(
                read_json(args.hits),
                args.snapshot_id,
                args.max_context_tokens,
                args.max_parents,
            )
            if args.output:
                if args.output.resolve().is_relative_to(args.bundle.resolve()):
                    raise ImportProblem("resolve_output_must_be_outside_bundle")
                atomic_json(args.output, result)
            else:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        from .chunk_boundary_model import BoundaryPlanner
        from .chunk_pipeline import build_chunks

        config = ChunkConfig(**(read_json(args.config) if args.config else {})).validate()
        if args.allow_model and (args.boundary_state is None or args.pricing is None):
            raise ImportProblem("model_requires_persistent_allowance_and_verified_pricing")
        planner = None
        if args.boundary_state:
            state = args.boundary_state.absolute()
            protected = [
                args.source,
                args.parsed,
                args.audit,
                args.repaired,
                args.output,
            ]
            if any(
                state.resolve().is_relative_to(p.resolve())
                or p.resolve().is_relative_to(state.resolve())
                for p in protected
            ):
                raise ImportProblem("boundary_state_must_be_separate")
            if any(p.is_symlink() for p in (state, *state.parents)):
                raise ImportProblem("symlink_root_not_allowed")
            planner = BoundaryPlanner(
                state,
                config=config,
                api_key=os.environ.get("DEEPSEEK_API_KEY") if args.allow_model else None,
                pricing=read_json(args.pricing) if args.pricing else None,
            )
        result = build_chunks(
            source=args.source,
            parsed=args.parsed,
            audit=args.audit,
            repaired=args.repaired,
            output=args.output,
            tokenizer=args.tokenizer,
            config=config,
            include=args.include,
            preservation=args.preservation,
            boundary_planner=planner,
        )
        print(
            json.dumps(
                {
                    "snapshot_id": result["snapshot_id"],
                    "summary": result["summary"],
                    "boundary_usage": result["boundary_usage"],
                    "reused": result.get("reused", False),
                },
                ensure_ascii=False,
            )
        )
        return 0
    except ImportProblem as exc:
        print(f"Chunk error: {exc}")
        return 1
    except (OSError, ValueError, KeyError, TypeError, ImportError):
        print("Chunk error: invalid_or_unavailable_chunk_input_or_dependency")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
