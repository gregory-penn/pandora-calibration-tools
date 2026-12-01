#!/usr/bin/env python3
"""Validate ECAL/HCAL theta-energy calibration tables with closure summaries."""

from __future__ import annotations

import argparse
from array import array
import json
import math
import os
import statistics
import time

from calibration_lib import (
    add_input_format_args,
    apply_ecal_calibration,
    apply_hadronic_calibration,
    get_ecal_table_energy,
    get_hadronic_table_energy,
    find_single_primary,
    get_best_cluster,
    get_cluster_energy_split,
    iter_events,
    load_table_json,
    mcp_theta,
    parse_int_list,
    require_collection,
    resolve_input_files,
    resolve_mc_collection,
    sum_collection_energy,
)


def summarize(values):
    if not values:
        return {"n": 0, "mean": None, "median": None, "stdev": None}
    return {
        "n": len(values),
        "mean": sum(values) / float(len(values)),
        "median": statistics.median(values),
        "stdev": statistics.pstdev(values),
    }


def _quantile(sorted_values, q):
    """
    Linear-interpolation quantile of an already sorted list.
    q requests the quantile, returns the value that corresponds to the q quantile.
    """
    pos = q * (len(sorted_values) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(sorted_values) - 1)
    return sorted_values[lo] + (pos - lo) * (sorted_values[hi] - sorted_values[lo])


def _median_with_error(values):
    """
    Return (median, uncertainty). The uncertainty is 1.2533 * sigma / sqrt(n), the asymptotic standard
    error of a median for a Gaussian of width sigma, with sigma taken as half the 16-84 % quantile width
    so that tails do not inflate it.
    See https://en.wikipedia.org/wiki/Median#Sampling_distribution for info.
    TODO: Just copy whatever Rose did for the paper.
    """
    s = sorted(values)
    median = _quantile(s, 0.5)
    if len(s) < 2:
        return median, None
    sigma = 0.5 * (_quantile(s, 0.84) - _quantile(s, 0.16))
    return median, 1.2533 * sigma / math.sqrt(len(s))


def _theta_groups(theta_edges):
    """
    Group polar angles symmetrically about 90 deg: theta is folded to min(theta, pi - theta) and binned with
    the table's theta edges below pi/2 (plus pi/2). For the default 8-bin table this gives 4 groups.
    """
    edges = sorted(set([e for e in theta_edges if e < 0.5 * math.pi] + [0.5 * math.pi]))
    return edges


def linearity(records, energy_edges, theta_edges):
    """
    Response versus true energy from records (truth_e, theta, e_before, e_after), where e_before is the
    energy with the flat constants only and e_after includes the theta-energy table factor.

    For each true-energy bin: median of E/E_true before and after, their uncertainties, the number of
    events and the mean true energy. Computed for all theta and for theta groups folded about 90 deg.
    """
    group_edges = _theta_groups(theta_edges)

    def bins_for(selected):
        rows = []
        for i in range(len(energy_edges) - 1):
            lo, hi = energy_edges[i], energy_edges[i + 1]
            in_bin = [r for r in selected if lo <= r[0] < hi]
            row = {"e_true_low": lo, "e_true_high": hi, "n": len(in_bin)}
            if in_bin:
                row["e_true_mean"] = sum(r[0] for r in in_bin) / len(in_bin)
                for tag, k in (("before", 2), ("after", 3)):
                    median, err = _median_with_error([r[k] / r[0] for r in in_bin])
                    row[f"response_{tag}_median"] = median
                    row[f"response_{tag}_median_error"] = err
            rows.append(row)
        return rows

    groups = {}
    for j in range(len(group_edges) - 1):
        lo, hi = group_edges[j], group_edges[j + 1]
        name = f"{math.degrees(lo):.1f}-{math.degrees(hi):.1f}deg_folded"
        groups[name] = {
            "theta_folded_low_rad": lo,
            "theta_folded_high_rad": hi,
            "bins": bins_for([r for r in records if lo <= min(r[1], math.pi - r[1]) < hi]),
        }
    return {
        "definition": "response = E / E_true per event; median per true-energy bin; "
        "before = flat constants only, after = with theta-energy table",
        "energy_edges": list(energy_edges),
        "all_theta": bins_for(records),
        "theta_groups": groups,
    }


def _print_linearity(label, lin):
    print(f"\nLinearity, {label}: median E/E_true per true-energy bin (all theta)")
    print(f"{'E_true [GeV]':>16} {'n':>6} {'before':>16} {'after':>16}")
    for row in lin["all_theta"]:
        rng = f"{row['e_true_low']:g}-{row['e_true_high']:g}"
        if row["n"] == 0:
            print(f"{rng:>16} {0:>6}")
            continue
        cells = []
        for tag in ("before", "after"):
            m, e = row[f"response_{tag}_median"], row[f"response_{tag}_median_error"]
            cells.append(f"{m:.3f} +- {e:.3f}" if e is not None else f"{m:.3f}")
        print(f"{rng:>16} {row['n']:>6} {cells[0]:>16} {cells[1]:>16}")


def _plot_linearity(label, lin, out_dir):
    """Two panels: all theta before/after the table, and after the table per folded theta group."""
    import ROOT  # type: ignore

    ROOT.gROOT.SetBatch(True)
    ROOT.gStyle.SetOptStat(0)
    os.makedirs(out_dir, exist_ok=True)
    keep = []

    def graph(rows, tag, color, marker):
        pts = [r for r in rows if r["n"] > 0 and r.get(f"response_{tag}_median_error") is not None]
        g = ROOT.TGraphErrors(len(pts))
        for i, r in enumerate(pts):
            g.SetPoint(i, r["e_true_mean"], r[f"response_{tag}_median"])
            g.SetPointError(i, 0.0, r[f"response_{tag}_median_error"])
        g.SetMarkerColor(color)
        g.SetLineColor(color)
        g.SetMarkerStyle(marker)
        g.SetMarkerSize(1.2)
        keep.append(g)
        return g

    all_values = [
        r[f"response_{t}_median"]
        for rows in [lin["all_theta"]] + [g["bins"] for g in lin["theta_groups"].values()]
        for r in rows
        if r["n"] > 0
        for t in ("before", "after")
    ]
    y_lo = min(all_values + [0.9]) - 0.05
    y_hi = max(all_values + [1.1]) + 0.05
    # Logarithmic energy axis, so the low-energy points are not compressed; points sit at the mean true
    # energy of their bin, which is always > 0.
    x_values = [r["e_true_mean"] for r in lin["all_theta"] if r["n"] > 0]
    x_lo = 0.5 * min(x_values)
    x_hi = 1.5 * lin["energy_edges"][-1]

    canvas = ROOT.TCanvas(f"c_{label}_linearity", "", 1600, 700)
    canvas.Divide(2, 1)
    titles = [
        f"{label}: response, all #theta;E_{{true}} [GeV];median E / E_{{true}}",
        f"{label}: response after 2D correction, by #theta;E_{{true}} [GeV];median E / E_{{true}}",
    ]
    for pad_index, title in enumerate(titles, start=1):
        canvas.cd(pad_index)
        ROOT.gPad.SetGridy()
        ROOT.gPad.SetLogx()
        frame = ROOT.gPad.DrawFrame(x_lo, y_lo, x_hi, y_hi, title)
        keep.append(frame)
        line = ROOT.TLine(x_lo, 1.0, x_hi, 1.0)
        line.SetLineStyle(2)
        line.Draw()
        keep.append(line)
        legend = ROOT.TLegend(0.45, 0.15, 0.89, 0.35)
        keep.append(legend)
        if pad_index == 1:
            for tag, color, marker, text in (
                ("before", ROOT.kRed + 1, 24, "Flat constants only"),
                ("after", ROOT.kBlue + 1, 20, "2D calibration"),
            ):
                g = graph(lin["all_theta"], tag, color, marker)
                g.Draw("P SAME")
                legend.AddEntry(g, text, "p")
        else:
            colors = [ROOT.kBlue + 1, ROOT.kGreen + 2, ROOT.kOrange + 7, ROOT.kMagenta + 1, ROOT.kCyan + 2, ROOT.kGray + 2]
            for k, (name, group) in enumerate(lin["theta_groups"].items()):
                g = graph(group["bins"], "after", colors[k % len(colors)], 20 + k)
                g.Draw("P SAME")
                legend.AddEntry(g, name.replace("deg_folded", " deg"), "p")
        legend.Draw()

    png = os.path.join(out_dir, f"{label}_linearity.png")
    canvas.SaveAs(png)
    return png


def _make_root_hist2(name, title, x_edges, y_edges):
    import ROOT  # type: ignore

    return ROOT.TH2F(
        name,
        title,
        len(x_edges) - 1,
        array("d", x_edges),
        len(y_edges) - 1,
        array("d", y_edges),
    )


def _make_root_hist1(name, title, x_edges):
    import ROOT  # type: ignore

    return ROOT.TH1F(name, title, len(x_edges) - 1, array("d", x_edges))


def _plot_table(table, out_dir):
    import ROOT  # type: ignore

    ROOT.gROOT.SetBatch(True)
    ROOT.gStyle.SetOptStat(0)
    os.makedirs(out_dir, exist_ok=True)

    n_theta = len(table.theta_edges) - 1
    n_energy = len(table.energy_edges) - 1
    tag = table.domain.lower()

    h_scale = _make_root_hist2(
        f"{tag}_scale_map",
        f"{table.domain} calibration scale;theta [rad];energy [GeV]",
        table.theta_edges,
        table.energy_edges,
    )
    h_count = _make_root_hist2(
        f"{tag}_count_map",
        f"{table.domain} calibration bin counts;theta [rad];energy [GeV]",
        table.theta_edges,
        table.energy_edges,
    )

    h_theta_mean = _make_root_hist1(
        f"{tag}_theta_mean_scale",
        f"{table.domain} mean scale vs theta;theta [rad];scale",
        table.theta_edges,
    )
    h_theta_weighted = _make_root_hist1(
        f"{tag}_theta_weighted_scale",
        f"{table.domain} count-weighted scale vs theta;theta [rad];scale",
        table.theta_edges,
    )

    for i_theta in range(n_theta):
        weighted_sum = 0.0
        count_sum = 0.0
        mean_sum = 0.0
        for i_energy in range(n_energy):
            idx = i_theta * n_energy + i_energy
            scale = table.scales[idx]
            count = table.counts[idx]
            h_scale.SetBinContent(i_theta + 1, i_energy + 1, scale)
            h_count.SetBinContent(i_theta + 1, i_energy + 1, count)
            mean_sum += scale
            weighted_sum += scale * count
            count_sum += count
        h_theta_mean.SetBinContent(i_theta + 1, mean_sum / float(n_energy))
        if count_sum > 0:
            h_theta_weighted.SetBinContent(i_theta + 1, weighted_sum / count_sum)
        else:
            h_theta_weighted.SetBinContent(i_theta + 1, 1.0)

    root_path = os.path.join(out_dir, f"{tag}_calibration_plots.root")
    fout = ROOT.TFile(root_path, "RECREATE")
    for h in (h_scale, h_count, h_theta_mean, h_theta_weighted):
        h.Write()
    fout.Close()

    c1 = ROOT.TCanvas(f"c_{tag}_scale", "", 900, 700)
    c1.SetRightMargin(0.15)
    h_scale.Draw("COLZ")
    c1.SaveAs(os.path.join(out_dir, f"{tag}_scale_map.png"))

    c2 = ROOT.TCanvas(f"c_{tag}_count", "", 900, 700)
    c2.SetRightMargin(0.15)
    c2.SetLogz()
    h_count.Draw("COLZ")
    c2.SaveAs(os.path.join(out_dir, f"{tag}_count_map.png"))

    c3 = ROOT.TCanvas(f"c_{tag}_theta", "", 900, 700)
    h_theta_weighted.SetLineColor(ROOT.kBlue + 1)
    h_theta_weighted.SetLineWidth(3)
    h_theta_weighted.Draw("HIST")
    h_theta_mean.SetLineColor(ROOT.kRed + 1)
    h_theta_mean.SetLineWidth(2)
    h_theta_mean.SetLineStyle(2)
    h_theta_mean.Draw("HIST SAME")
    leg = ROOT.TLegend(0.58, 0.76, 0.89, 0.89)
    leg.AddEntry(h_theta_weighted, "weighted mean", "l")
    leg.AddEntry(h_theta_mean, "simple mean", "l")
    leg.Draw()
    c3.SaveAs(os.path.join(out_dir, f"{tag}_theta_profiles.png"))

    return {
        "root": root_path,
        "scale_map_png": os.path.join(out_dir, f"{tag}_scale_map.png"),
        "count_map_png": os.path.join(out_dir, f"{tag}_count_map.png"),
        "theta_profiles_png": os.path.join(out_dir, f"{tag}_theta_profiles.png"),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inputs", nargs="+", default=[], help="Fallback inputs used for both ECAL and HCAL validation.")
    parser.add_argument("--ecal-inputs", nargs="+", default=[], help="Inputs used for ECAL closure validation.")
    parser.add_argument("--hcal-inputs", nargs="+", default=[], help="Inputs used for HCAL and total closure validation.")
    parser.add_argument(
        "--file-glob",
        default=None,
        help="Glob used when an input is a directory (default: *.edm4hep.root for edm4hep, *.slcio for lcio, "
        "both for auto).",
    )
    add_input_format_args(parser)
    parser.add_argument("--recursive", action="store_true")
    parser.add_argument("--max-events", type=int, default=-1)
    parser.add_argument("--eta-max", type=float, default=2.436)
    parser.add_argument("--require-single-primary", action="store_true")
    parser.add_argument(
        "--mc-collection",
        default=None,
        help="MC particle collection (default: MCParticles for edm4hep, MCParticle for lcio).",
    )
    parser.add_argument("--energy-source", choices=["clusters", "hits"], default="clusters")
    parser.add_argument("--cluster-collection", default="PandoraClusters")
    parser.add_argument("--ecal-subdet-index", type=int, default=0)
    parser.add_argument("--hcal-subdet-index", type=int, default=1)
    parser.add_argument("--skip-missing-subdet-split", action="store_true")
    parser.add_argument("--ecal-barrel-collection", default="ECalBarrelCollection")
    parser.add_argument("--ecal-endcap-collection", default="ECalEndcapCollection")
    parser.add_argument("--hcal-barrel-collection", default="HCalBarrelCollection")
    parser.add_argument("--hcal-endcap-collection", default="HCalEndcapCollection")
    parser.add_argument("--ecal-pdg-ids", default="22")
    parser.add_argument("--hcal-pdg-ids", default="2112,211,111")
    parser.add_argument("--ecal-calibration")
    parser.add_argument("--hcal-calibration")
    parser.add_argument("--hadronic-calibration")
    parser.add_argument("--output", required=True, help="Output JSON summary")
    parser.add_argument(
        "--plot-dir",
        default="",
        help="If set, write ECAL/HCAL calibration plots (.png + .root) to this directory.",
    )
    parser.add_argument(
        "--linearity-energy-bins",
        default="0,50,100,200,500,1000,2000,3000,4000,5000",
        help="Comma-separated TRUE-energy bin edges in GeV for the linearity test (response vs E_true).",
    )
    args = parser.parse_args()

    ecal_inputs = args.ecal_inputs if args.ecal_inputs else args.inputs
    hcal_inputs = args.hcal_inputs if args.hcal_inputs else args.inputs
    if not ecal_inputs and not hcal_inputs:
        raise RuntimeError("No input paths provided. Use --inputs or --ecal-inputs/--hcal-inputs.")

    ecal_files, ecal_format = resolve_input_files(ecal_inputs, args.input_format, args.file_glob, args.recursive)
    hcal_files, hcal_format = resolve_input_files(hcal_inputs, args.input_format, args.file_glob, args.recursive)
    # Accepted table combinations: --ecal-calibration alone (EM closure), --hadronic-calibration alone
    # (hadronic closure), both (each closure on its own inputs), or the legacy --ecal-calibration +
    # --hcal-calibration pair (ECAL, HCAL and total closure).
    if args.hadronic_calibration and args.hcal_calibration:
        raise RuntimeError("Use either --hadronic-calibration or --hcal-calibration, not both.")
    if args.hcal_calibration and not args.ecal_calibration:
        raise RuntimeError("--hcal-calibration needs --ecal-calibration (the legacy ECAL+HCAL pair).")
    if not args.ecal_calibration and not args.hadronic_calibration:
        raise RuntimeError("Provide --ecal-calibration and/or --hadronic-calibration (or the ECAL+HCAL pair).")
    validate_hcal_inputs = bool(args.hadronic_calibration or args.hcal_calibration)

    if not ecal_files and args.ecal_calibration:
        raise RuntimeError("No ECAL input files found.")
    if not hcal_files and validate_hcal_inputs:
        raise RuntimeError("No HCAL input files found.")

    ecal_table = load_table_json(args.ecal_calibration) if args.ecal_calibration else None
    hcal_table = load_table_json(args.hcal_calibration) if args.hcal_calibration else None
    hadronic_table = load_table_json(args.hadronic_calibration) if args.hadronic_calibration else None
    ecal_pdgs = parse_int_list(args.ecal_pdg_ids)
    hcal_pdgs = parse_int_list(args.hcal_pdg_ids)
    ecal_mc_collection = resolve_mc_collection(args.mc_collection, ecal_format) if ecal_format else None
    hcal_mc_collection = resolve_mc_collection(args.mc_collection, hcal_format) if hcal_format else None

    collection_names = [
        args.cluster_collection,
        args.ecal_barrel_collection,
        args.ecal_endcap_collection,
        args.hcal_barrel_collection,
        args.hcal_endcap_collection,
    ]

    events_total_ecal = 0
    events_total_hcal = 0
    ecal_closure = []
    hcal_closure = []
    total_closure = []
    hadronic_closure = []
    # Linearity records: (truth_e, theta, energy before table, energy after table)
    ecal_linearity_records = []
    hadronic_linearity_records = []
    t0 = time.time()

    ecal_validation_files = ecal_files if ecal_table else []
    for event in iter_events(ecal_validation_files, ecal_format, collection_names + [ecal_mc_collection]):
        if args.max_events > 0 and events_total_ecal >= args.max_events:
            break
        events_total_ecal += 1

        if args.energy_source == "clusters":
            cluster = get_best_cluster(event, args.cluster_collection)
            if cluster is None:
                continue
            total, ecal_e, _hcal_e, has_split = get_cluster_energy_split(
                cluster, ecal_index=args.ecal_subdet_index, hcal_index=args.hcal_subdet_index
            )
            if args.skip_missing_subdet_split and not has_split:
                continue
            ecal_measured = ecal_e
        else:
            ecal_measured = (
                sum_collection_energy(event, args.ecal_barrel_collection)
                + sum_collection_energy(event, args.ecal_endcap_collection)
            )

        mcp_ecal = find_single_primary(
            require_collection(event, ecal_mc_collection),
            pdg_ids=ecal_pdgs,
            eta_max=args.eta_max,
            require_single=args.require_single_primary,
        )
        if mcp_ecal is not None and ecal_measured > 0.0:
            truth_e = mcp_ecal.getEnergy()
            theta = mcp_theta(mcp_ecal)
            ecal_corr = apply_ecal_calibration(ecal_table, theta, ecal_measured)
            if ecal_corr > 0.0:
                ecal_closure.append(truth_e / ecal_corr)
                ecal_linearity_records.append(
                    (truth_e, theta, get_ecal_table_energy(ecal_table, ecal_measured), ecal_corr)
                )

    hcal_validation_files = hcal_files if validate_hcal_inputs else []
    for event in iter_events(hcal_validation_files, hcal_format, collection_names + [hcal_mc_collection]):
        if args.max_events > 0 and events_total_hcal >= args.max_events:
            break
        events_total_hcal += 1

        if args.energy_source == "clusters":
            cluster = get_best_cluster(event, args.cluster_collection)
            if cluster is None:
                continue
            _total, ecal_e, hcal_e, has_split = get_cluster_energy_split(
                cluster, ecal_index=args.ecal_subdet_index, hcal_index=args.hcal_subdet_index
            )
            if args.skip_missing_subdet_split and not has_split:
                continue
            ecal_measured = ecal_e
            hcal_measured = hcal_e
        else:
            ecal_measured = (
                sum_collection_energy(event, args.ecal_barrel_collection)
                + sum_collection_energy(event, args.ecal_endcap_collection)
            )
            hcal_measured = (
                sum_collection_energy(event, args.hcal_barrel_collection)
                + sum_collection_energy(event, args.hcal_endcap_collection)
            )
        mcp_hcal = find_single_primary(
            require_collection(event, hcal_mc_collection),
            pdg_ids=hcal_pdgs,
            eta_max=args.eta_max,
            require_single=args.require_single_primary,
        )
        if mcp_hcal is not None and hcal_measured > 0.0:
            truth_e = mcp_hcal.getEnergy()
            theta = mcp_theta(mcp_hcal)
            if hadronic_table:
                hadronic_corr = apply_hadronic_calibration(hadronic_table, theta, ecal_measured, hcal_measured)
                if hadronic_corr > 0.0:
                    hadronic_closure.append(truth_e / hadronic_corr)
                    hadronic_linearity_records.append(
                        (
                            truth_e,
                            theta,
                            get_hadronic_table_energy(hadronic_table, ecal_measured, hcal_measured),
                            hadronic_corr,
                        )
                    )
            else:
                ecal_corr = apply_ecal_calibration(ecal_table, theta, ecal_measured)
                target_hcal = truth_e - ecal_corr
                if target_hcal > 0.0:
                    hcal_corr = hcal_table.lookup(theta, hcal_measured) * hcal_measured
                    if hcal_corr > 0.0:
                        hcal_closure.append(target_hcal / hcal_corr)
                total_corr = ecal_corr + hcal_table.lookup(theta, hcal_measured) * hcal_measured
                if total_corr > 0.0:
                    total_closure.append(truth_e / total_corr)

    summary = {
        "created_unix": int(time.time()),
        "runtime_sec": round(time.time() - t0, 3),
        "events_total_ecal": events_total_ecal,
        "events_total_hcal": events_total_hcal,
        "files_ecal": len(ecal_files),
        "files_hcal": len(hcal_files),
        "ecal_closure_truth_over_corrected": summarize(ecal_closure),
        "hcal_closure_target_over_corrected": summarize(hcal_closure),
        "total_closure_truth_over_corrected": summarize(total_closure),
        "hadronic_closure_truth_over_corrected": summarize(hadronic_closure),
        "inputs": {
            "ecal_inputs": ecal_inputs,
            "hcal_inputs": hcal_inputs,
            "ecal_input_format": ecal_format,
            "hcal_input_format": hcal_format,
            "ecal_mc_collection": ecal_mc_collection,
            "hcal_mc_collection": hcal_mc_collection,
            "ecal_calibration": args.ecal_calibration,
            "hcal_calibration": args.hcal_calibration,
            "hadronic_calibration": args.hadronic_calibration,
            "ecal_pdg_ids": ecal_pdgs,
            "hcal_pdg_ids": hcal_pdgs,
            "energy_source": args.energy_source,
            "cluster_collection": args.cluster_collection,
            "ecal_subdet_index": args.ecal_subdet_index,
            "hcal_subdet_index": args.hcal_subdet_index,
            "skip_missing_subdet_split": bool(args.skip_missing_subdet_split),
        },
    }

    linearity_edges = [float(x) for x in args.linearity_energy_bins.split(",") if x.strip()]
    linearity_results = {}
    if ecal_linearity_records:
        linearity_results["ecal"] = linearity(ecal_linearity_records, linearity_edges, ecal_table.theta_edges)
    if hadronic_linearity_records:
        linearity_results["hadronic"] = linearity(
            hadronic_linearity_records, linearity_edges, hadronic_table.theta_edges
        )
    summary["linearity"] = linearity_results

    if args.plot_dir:
        tables = {"ecal": ecal_table, "hcal": hcal_table, "hadronic": hadronic_table}
        summary["plot_outputs"] = {
            name: _plot_table(table, args.plot_dir) for name, table in tables.items() if table is not None
        }
        for name, lin in linearity_results.items():
            summary["plot_outputs"].setdefault(name, {})["linearity_png"] = _plot_linearity(name, lin, args.plot_dir)

    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2, sort_keys=True)
    print(f"Wrote validation summary: {args.output}")
    print(json.dumps(summary["ecal_closure_truth_over_corrected"], indent=2))
    print(json.dumps(summary["hcal_closure_target_over_corrected"], indent=2))
    print(json.dumps(summary["hadronic_closure_truth_over_corrected"], indent=2))
    for name, lin in linearity_results.items():
        _print_linearity(name, lin)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
