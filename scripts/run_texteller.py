#!/usr/bin/env python3
"""Render formula images (f0001.png ... cropped by formula-batches) as LaTeX with TexTeller -- formula route 3 (stages section 2.5).
  python3 run_texteller.py <formula image folder> --out <folder>/texteller.json [--model-dir <weights folder>] [--device cpu|mps|cuda]
The result {"lib": "TexTeller", "results": {"f0001": {"latex": ..., "seconds": ...}}} is taken by `tr_tool.py formula-ocr-merge`.
This script alone needs Python packages: texteller 1.0.2 (it pulls in torch and transformers==4.47) and about 1.2 GB of weights.
Without the packages it exits with 2 -- then take formula route 1 or 2. tr_tool.py runs without these packages."""
import argparse, glob, json, os, sys, time


def main():
    p = argparse.ArgumentParser()
    p.add_argument("image_dir")
    p.add_argument("--out", required=True)
    p.add_argument("--model-dir", help="folder of already downloaded weights (if not given, texteller downloads them itself)")
    p.add_argument("--device", default="cpu")
    a = p.parse_args()
    try:
        import torch
        from texteller import load_model, load_tokenizer, img2latex
    except ImportError as e:
        print(f"cannot import texteller: {e}\n  install: pip install texteller==1.0.2   (without it, take formula route 1 or 2)", file=sys.stderr)
        return 2
    t0 = time.time()
    model = load_model(a.model_dir) if a.model_dir else load_model()
    tok = load_tokenizer(a.model_dir) if a.model_dir else load_tokenizer()
    load = time.time() - t0
    results = {}
    if os.path.exists(a.out):                      # if interrupted, continue from the answers already received
        results = json.load(open(a.out, encoding="utf-8")).get("results", {})
    for path in sorted(glob.glob(os.path.join(a.image_dir, "f[0-9]*.png"))):
        fid = os.path.basename(path)[:-4]
        if fid in results:
            continue
        t = time.time()
        latex = img2latex(model, tok, [path], device=torch.device(a.device), keep_style=True)[0]
        results[fid] = {"latex": latex, "seconds": round(time.time() - t, 2)}
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump({"lib": "TexTeller", "load_seconds": round(load, 1), "results": results}, f, ensure_ascii=False, indent=1)
    print(f"formulas {len(results)} -> {a.out} (model load {load:.1f}s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
