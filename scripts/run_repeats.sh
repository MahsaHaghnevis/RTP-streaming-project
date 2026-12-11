#!/bin/bash
# =====================================================================
# Repeat the experiments whose result depends on chance (random loss / jitter
# from netem) two more times, so every one of them has 3 runs (mean +- std).
#   bash scripts/run_repeats.sh        (about 35 minutes, no typing needed)
# The first runs and their screenshots are not touched.
# Results: 04_results/experiments/<ID>_<name>_r2 and _r3, summary_repeats.csv
# =====================================================================
RANDOM_RUNS="E15 E16 E17 E18 E19 E20 E30 E31 E32 E33 E34 E35 E36 E37 E38 E39"
cd "$HOME/rtp-project" || exit 1
for r in 2 3; do
  echo; echo "################ repetition $r of 3 ################"
  REP=$r bash scripts/run_experiments.sh 30 $RANDOM_RUNS || exit 1
done
echo; echo ">>> all repetitions done"
