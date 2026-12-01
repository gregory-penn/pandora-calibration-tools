#!/usr/bin/env python3
"""
Energy resolution of single particles as a function of true energy, with the hadronic (or EM) theta-energy
table applied offline, in the same way as validate_theta_energy_calibration.py applies it.

For each event:
  - the truth particle is the highest-energy generator-status-1 particle with one of --pdg-ids and |eta| < --eta-max;
  - the cluster is the highest-energy cluster of --cluster-collection, and its subdetector energies give
    ECAL and HCAL;
  - E_flat = ecal_to_had * ECAL + hcal_to_had * HCAL (hadronic table; the constants are read from the
    table metadata) or ecal_to_em * ECAL (EM table);
  - E_reco = table factor at (true theta, E_flat) * E_flat;
  - the response is r = (E_reco - E_true) / E_true.

Events are binned in true energy. In each bin the width of r is the half-width of the central 68.27 %
interval, sigma68 = (q84.135 - q15.865) / 2, which equals the standard deviation for a Gaussian. Its
statistical uncertainty is the standard deviation of sigma68 over --bootstrap resamples of the events in that
bin (resampling with replacement). The same is done for E_flat, without the table.
TODO: Look at how Rose defines the uncertatinties and copy that

sigma68 versus E_true is fitted with sigma/E = sqrt(a^2 / E + b^2 / E^2 + c^2) (stochastic term a, noise term b in
GeV, constant term c), the form expected for a sampling calorimeter. k4Reco doesn't apply and noise, so without BIB the
noise term can be a bit useless. In this case, the best fit b-value goes to zero, and the symmetric (parabolic) errors 
can be unreliable. MINOS errors, from the chi2 profile, are therefore reported as well.

The per-event records are written to <output-dir>/records.json; --records re-uses that file and skips reading
the input files.
"""

from __future__ import annotations

import argparse
from array import array
import json
import math
import os
import random
import time

from calibration_lib import (
    add_input_format_args,
    find_single_primary,
    get_best_cluster,
    get_cluster_energy_split,
    iter_events,
    load_table_json,
    mcp_theta,
    parse_float_list,
    parse_int_list,
    require_collection,
    resolve_input_files,
    resolve_mc_collection,
)

# Central 68.27 % interval: the fraction of a Gaussian within +-1 standard deviation.
Q_LO = 0.158655
Q_HI = 0.841345


def quantile(sorted_values, q):
    """Linear-interpolation quantile of an already sorted list."""
    pos = q * (len(sorted_values) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(sorted_values) - 1)
    return sorted_values[lo] + (pos - lo) * (sorted_values[hi] - sorted_values[lo])


def sigma68(values):
    s = sorted(values)
    return 0.5 * (quantile(s, Q_HI) - quantile(s, Q_LO))


def median(values):
    return quantile(sorted(values), 0.5)


def bootstrap_std(values, statistic, n_resamples, rng):
    """
    Standard deviation of ``statistic`` over ``n_resamples`` resamples of ``values`` with replacement.
    TODO: Probably OK, but I should understand what Rose did on the MAIA paper and copy that for comparison
    """
    n = len(values)
    estimates = [statistic([values[rng.randrange(n)] for _ in range(n)]) for _ in range(n_resamples)]
    mean = sum(estimates) / n_resamples
    return math.sqrt(sum((x - mean) ** 2 for x in estimates) / (n_resamples - 1))


def read_records(args, table):
    files, input_format = resolve_input_files(args.inputs, args.input_format, None, False)
    if not files:
        raise RuntimeError("No input files found.")
    mc_collection = resolve_mc_collection(args.mc_collection, input_format)
    pdgs = parse_int_list(args.pdg_ids)
    meta = table.metadata
    hadronic = meta.get("energy_basis") == "hadronic"
    if hadronic:
        k_ecal, k_hcal = float(meta["ecal_to_had_gev"]), float(meta["hcal_to_had_gev"])
    else:
        k_ecal, k_hcal = float(meta["ecal_to_em_gev"]), 0.0

    records = []
    counts = {"events": 0, "no_truth_particle": 0, "no_cluster": 0, "no_subdetector_split": 0, "zero_energy": 0}
    for event in iter_events(files, input_format, [args.cluster_collection, mc_collection]):
        counts["events"] += 1
        mcp = find_single_primary(require_collection(event, mc_collection), pdg_ids=pdgs, eta_max=args.eta_max,
                                  require_single=False)
        if mcp is None:
            counts["no_truth_particle"] += 1
            continue
        cluster = get_best_cluster(event, args.cluster_collection)
        if cluster is None:
            counts["no_cluster"] += 1
            continue
        _total, ecal, hcal, has_split = get_cluster_energy_split(cluster)
        if not has_split:
            counts["no_subdetector_split"] += 1
            continue
        e_flat = k_ecal * ecal + k_hcal * hcal
        if e_flat <= 0.0:
            counts["zero_energy"] += 1
            continue
        theta = mcp_theta(mcp)
        records.append({
            "e_true": mcp.getEnergy(), "theta": theta, "ecal": ecal, "hcal": hcal,
            "e_flat": e_flat, "e_reco": table.lookup(theta, e_flat) * e_flat,
        })
    return records, counts, {"k_ecal": k_ecal, "k_hcal": k_hcal, "basis": meta.get("energy_basis")}


def analyse(records, edges, min_events, n_resamples, seed):
    rng = random.Random(seed)
    rows = []
    for lo, hi in zip(edges[:-1], edges[1:]):
        sel = [r for r in records if lo <= r["e_true"] < hi]
        row = {"e_lo": lo, "e_hi": hi, "n": len(sel), "used": len(sel) >= min_events}
        if sel:
            row["e_true_median"] = median([r["e_true"] for r in sel])
        if row["used"]:
            for tag, key in (("table", "e_reco"), ("flat", "e_flat")):
                resp = [(r[key] - r["e_true"]) / r["e_true"] for r in sel]
                row[f"{tag}_sigma68"] = sigma68(resp)
                row[f"{tag}_sigma68_error"] = bootstrap_std(resp, sigma68, n_resamples, rng)
                row[f"{tag}_median"] = median(resp)
                row[f"{tag}_median_error"] = bootstrap_std(resp, median, n_resamples, rng)
        rows.append(row)
    return rows


def fit_and_plot(rows, out_dir, label):
    import ROOT  # type: ignore

    ROOT.gROOT.SetBatch(True)
    ROOT.gStyle.SetOptStat(0)
    used = [r for r in rows if r["used"]]
    x_lo, x_hi = 0.5 * min(r["e_lo"] for r in used if r["e_lo"] > 0), 1.5 * used[-1]["e_hi"]
    keep = []

    def graph(tag, value, color, marker):
        g = ROOT.TGraphErrors(len(used))
        for i, r in enumerate(used):
            g.SetPoint(i, r["e_true_median"], r[f"{tag}_{value}"])
            g.SetPointError(i, 0.0, r[f"{tag}_{value}_error"])
        g.SetMarkerColor(color)
        g.SetLineColor(color)
        g.SetMarkerStyle(marker)
        g.SetMarkerSize(1.2)
        keep.append(g)
        return g

    fits = {}
    canvas = ROOT.TCanvas("c_resolution", "", 1600, 700)
    canvas.Divide(2, 1)
    styles = (("table", ROOT.kBlue + 1, 20, "2D calibration"), ("flat", ROOT.kRed + 1, 24, "Flat constants only"))

    canvas.cd(1)
    ROOT.gPad.SetLeftMargin(0.13)
    ROOT.gPad.SetLogx()
    ROOT.gPad.SetGridy()
    y_hi = 1.3 * max(r[f"{t}_sigma68"] + r[f"{t}_sigma68_error"] for r in used for t in ("table", "flat"))
    frame = ROOT.gPad.DrawFrame(x_lo, 0.0, x_hi, y_hi,
                                f"{label}: resolution;E_{{true}} [GeV];#sigma_{{68}} of (E_{{reco}} - E_{{true}}) / E_{{true}}")
    keep.append(frame)
    legend = ROOT.TLegend(0.4, 0.7, 0.89, 0.89)
    keep.append(legend)
    for tag, color, marker, text in styles:
        g = graph(tag, "sigma68", color, marker)
        f = ROOT.TF1(f"fit_{tag}", "sqrt([0]*[0]/x + [1]*[1]/(x*x) + [2]*[2])", x_lo, x_hi)
        f.SetParameters(0.5, 0.1, 0.05)
        f.SetLineColor(color)
        result = g.Fit(f, "QSE0")  # E: MINOS errors
        fits[tag] = {"chi2": f.GetChisquare(), "ndf": f.GetNDF(), "status": int(result)}
        for k, name in enumerate(("a", "b", "c")):
            # Only the square of each term enters: report the magnitude, and MINOS errors as given.
            fits[tag][name] = abs(f.GetParameter(k))
            fits[tag][f"{name}_error"] = f.GetParError(k)
            fits[tag][f"{name}_minos"] = [result.LowerError(k), result.UpperError(k)]
        a, b, c = fits[tag]["a"], fits[tag]["b"], fits[tag]["c"]
        g.Draw("P SAME")
        f.Draw("SAME")
        keep.append(f)
        legend.AddEntry(g, f"{text}: {100 * a:.1f}%/#sqrt{{E}} #oplus {b:.2f}/E #oplus {100 * c:.1f}%", "p")
    legend.Draw()

    canvas.cd(2)
    ROOT.gPad.SetLeftMargin(0.13)
    ROOT.gPad.SetLogx()
    ROOT.gPad.SetGridy()
    values = [r[f"{t}_median"] for r in used for t in ("table", "flat")]
    # Leave the top 30% of the frame free for the legend.
    v_lo, v_hi = min(values + [0.0]) - 0.05, max(values + [0.0]) + 0.05
    frame2 = ROOT.gPad.DrawFrame(x_lo, v_lo, x_hi, v_hi + 0.45 * (v_hi - v_lo),
                                 f"{label}: median response;E_{{true}} [GeV];median (E_{{reco}} - E_{{true}}) / E_{{true}}")
    keep.append(frame2)
    line = ROOT.TLine(x_lo, 0.0, x_hi, 0.0)
    line.SetLineStyle(2)
    line.Draw()
    keep.append(line)
    legend2 = ROOT.TLegend(0.16, 0.75, 0.5, 0.89)
    keep.append(legend2)
    for tag, color, marker, text in styles:
        g = graph(tag, "median", color, marker)
        g.Draw("P SAME")
        legend2.AddEntry(g, text, "p")
    legend2.Draw()

    png = os.path.join(out_dir, f"{label}_resolution.png")
    canvas.SaveAs(png)
    canvas.SaveAs(png.replace(".png", ".root"))
    return png, fits


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--inputs", nargs="+", default=[], help="Reconstructed files (validation sample).")
    add_input_format_args(parser)
    parser.add_argument("--calibration", required=True, help="Theta-energy table JSON (hadronic or EM).")
    parser.add_argument("--pdg-ids", default="211")
    parser.add_argument("--mc-collection", default=None)
    parser.add_argument("--cluster-collection", default="PandoraClusters")
    parser.add_argument("--eta-max", type=float, default=2.45)
    parser.add_argument("--energy-bins", default="1,10,20,30,40,50,60,70,80,90,100,500,1000,1500,2000,3000,4000,5000",
                        help="True-energy bin edges in GeV.")
    parser.add_argument("--min-events", type=int, default=150, help="Bins with fewer events are not used.")
    parser.add_argument("--bootstrap", type=int, default=500, help="Bootstrap resamples per bin.")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--records", help="Re-use a records.json written by an earlier run instead of --inputs.")
    parser.add_argument("--label", default="pion")
    parser.add_argument("--output-dir", required=True)
    args = parser.parse_args()

    os.makedirs(args.output_dir, exist_ok=True)
    table = load_table_json(args.calibration)
    t0 = time.time()
    if args.records:
        with open(args.records) as f:
            stored = json.load(f)
        records, counts, constants = stored["records"], stored["counts"], stored["constants"]
        # The table may have changed since the records were written: apply the one given now.
        for r in records:
            r["e_reco"] = table.lookup(r["theta"], r["e_flat"]) * r["e_flat"]
    else:
        records, counts, constants = read_records(args, table)
        with open(os.path.join(args.output_dir, "records.json"), "w") as f:
            json.dump({"counts": counts, "constants": constants, "records": records}, f)

    edges = parse_float_list(args.energy_bins)
    rows = analyse(records, edges, args.min_events, args.bootstrap, args.seed)
    png, fits = fit_and_plot(rows, args.output_dir, args.label)

    summary = {"calibration": os.path.abspath(args.calibration), "constants": constants, "counts": counts,
               "events_used": len(records), "quantiles": [Q_LO, Q_HI], "bootstrap": args.bootstrap,
               "fit_function": "sigma/E = sqrt(a^2/E + b^2/E^2 + c^2), E and b in GeV", "fits": fits, "bins": rows}
    with open(os.path.join(args.output_dir, "resolution_summary.json"), "w") as f:
        json.dump(summary, f, indent=2)

    print(f"Events: {counts}; records used: {len(records)}; {time.time() - t0:.0f} s")
    print(f"{'E_true bin [GeV]':>18} {'n':>5} {'median E':>9} {'sigma68 (2D)':>16} {'sigma68 (flat)':>16} {'median r (2D)':>16}")
    for r in rows:
        line = f"{r['e_lo']:>8.0f} - {r['e_hi']:<7.0f} {r['n']:>5}"
        if r["used"]:
            line += (f" {r['e_true_median']:>9.1f} {r['table_sigma68']:>8.4f}+-{r['table_sigma68_error']:.4f}"
                     f" {r['flat_sigma68']:>8.4f}+-{r['flat_sigma68_error']:.4f}"
                     f" {r['table_median']:>+8.4f}+-{r['table_median_error']:.4f}")
        else:
            line += "   (too few events, not used)"
        print(line)
    for tag, fit in fits.items():
        terms = ", ".join(f"{n} = {fit[n]:.4f} +- {fit[n + '_error']:.4f} (MINOS {fit[n + '_minos'][0]:+.4f} "
                          f"{fit[n + '_minos'][1]:+.4f})" for n in ("a", "b", "c"))
        print(f"Fit {tag}: {terms}, chi2/ndf = {fit['chi2']:.1f}/{fit['ndf']}")
    print(f"Plot: {png}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
