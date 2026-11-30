#!/usr/bin/env python3
"""
mix_calc.py - Plan the leak tests: how much "dirty" water to add for each
contamination level, and what TDS the sensor should then read.

  python3 mix_calc.py --tank-litres 10 --base 180 --dirty 600
  python3 mix_calc.py --tank-litres 10 --base 180 --dirty 600 --drip-ml-min 10
  python3 mix_calc.py --tank-litres 10 --base 180 --dirty 20 --fractions 5 10 15   # rainwater (dilution)

Measure --base and --dirty with a handheld TDS meter on the day.
"""
import argparse


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--tank-litres", type=float, default=10.0, help="water in the mock tank before adding")
    p.add_argument("--base", type=float, required=True, help="TDS of the tank water (ppm)")
    p.add_argument("--dirty", type=float, required=True, help="TDS of the water you add (ppm)")
    p.add_argument("--fractions", type=float, nargs="+", default=[2, 5, 10, 20],
                   help="contamination levels to plan, in percent of the final mix")
    p.add_argument("--sigma", type=float, default=2.0, help="normal variation of the readings (ppm)")
    p.add_argument("--drip-ml-min", type=float, help="also estimate a slow drip at this rate")
    a = p.parse_args()

    margin = 4 * a.sigma
    print(f"Tank {a.tank_litres:g} L at {a.base:g} ppm, adding water at {a.dirty:g} ppm")
    print(f"Alarm margin about 4 x {a.sigma:g} = {margin:g} ppm (rule C); rule B also needs 15 ppm\n")
    print(f"{'level':>6} {'add (mL)':>9} {'expected ppm':>13} {'change':>8}  likely result")
    for pct in a.fractions:
        f = pct / 100.0
        add_l = f * a.tank_litres / (1 - f)          # volume so that it makes up f of the final mix
        expected = a.base + (a.dirty - a.base) * f
        change = expected - a.base
        if abs(change) >= max(15, margin * 2):
            verdict = "clearly caught (B, C, D)"
        elif abs(change) >= margin:
            verdict = "caught (C, D); near the limit"
        elif abs(change) >= margin / 2:
            verdict = "borderline: maybe D only"
        else:
            verdict = "probably missed"
        print(f"{pct:>5g}% {add_l * 1000:>9.0f} {expected:>13.1f} {change:>+8.1f}  {verdict}")
    need = margin / abs(a.dirty - a.base) * 100 if a.dirty != a.base else float("inf")
    print(f"\nSmallest level that crosses the {margin:g} ppm margin: about {need:.1f}%")
    if a.drip_ml_min:
        per_min = (a.dirty - a.base) * (a.drip_ml_min / 1000.0) / a.tank_litres
        print(f"Drip of {a.drip_ml_min:g} mL/min changes the tank by about {per_min:+.2f} ppm per minute "
              f"({per_min * 60:+.1f} ppm per hour); reaches the margin after ~{margin / abs(per_min):.0f} min")


if __name__ == "__main__":
    main()
