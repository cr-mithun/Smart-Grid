#ifndef POWER_FLOW_H
#define POWER_FLOW_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* ── Constants ────────────────────────────────────────────────────────────── */
#define MAX_NODES     32
#define MAX_LINES     64
#define MAX_PATHS     16
#define F0_HZ         50.0
#define H_INERTIA     3.5     /* seconds — weighted avg thermal/wind */
#define S_BASE_MVA    770.0   /* system base (total ext. capacity)   */

/* ── Data structures ──────────────────────────────────────────────────────── */

typedef struct {
    int    from;              /* node index */
    int    to;
    double voltage_kV;
    double max_MW;
    double R_ohm_per_km;
    double length_km;
    int    faulted;           /* 0 = healthy, 1 = faulted/isolated  */
} Line;

typedef struct {
    double P_MW;              /* active power through line           */
    double loss_MW;           /* I²R loss: P²·R·L / V²              */
    double loading_pct;       /* P / max_MW × 100                   */
    int    overloaded;        /* 1 if loading_pct > 95              */
} LineResult;

typedef struct {
    int    path_nodes[MAX_NODES];
    int    path_lines[MAX_LINES];
    int    hops;
    double total_loss_MW;     /* sum of I²R losses along path        */
    double bottleneck_MW;     /* minimum capacity along path         */
    int    valid;
} Path;

typedef struct {
    double frequency_Hz;
    double delta_f;
    double rocof;             /* rate of change of frequency (Hz/s)  */
    int    under_freq;        /* 1 if f < 49.5 Hz                    */
    int    over_freq;         /* 1 if f > 50.5 Hz                    */
} FreqResult;

typedef struct {
    double gen_total_MW;
    double load_total_MW;
    double loss_total_MW;
    double imbalance_MW;      /* gen - load - loss                   */
    FreqResult freq;
    LineResult line_results[MAX_LINES];
    double node_voltages[MAX_NODES]; /* per-unit voltage at each bus */
} PowerFlowResult;

/* ── Function prototypes ──────────────────────────────────────────────────── */

/**
 * calc_line_loss
 * Physics: P_loss = P² × R × L / V²
 * Derivation: I = P/(V·cosφ), P_loss = I²·R·L = P²·R·L/(V²·cos²φ)
 * We assume cosφ = 1 (unity PF) for simplified DC flow — conservative estimate.
 */
double calc_line_loss(double P_MW, double V_kV, double R_ohm_per_km, double length_km);

/**
 * calc_line_loading
 * Returns loading as fraction (0.0–1.0+). Values > 1.0 = overloaded.
 */
double calc_line_loading(double P_MW, double max_MW);

/**
 * calc_frequency
 * Swing equation (linearised): Δf = (P_gen - P_load) / (2·H·S_base) × f0
 * RoCoF = Δ(Pgen-Pload) / (2·H·S_base) × f0  [Hz/s, per 100ms tick]
 */
FreqResult calc_frequency(double P_gen_MW, double P_load_MW,
                           double prev_freq_Hz, double dt_s);

/**
 * calc_voltage_drop
 * Simplified: ΔV = P·R·L / V (MW, Ω/km, km, kV → kV drop)
 * Full: ΔV = (P·R + Q·X)·L / V ; Q assumed 0.3P (inductive loads)
 */
double calc_voltage_drop(double P_MW, double Q_MVAR, double V_kV,
                          double R_ohm_per_km, double X_ohm_per_km, double length_km);

/**
 * run_dc_power_flow
 * Solve DC power flow for n_nodes buses, n_lines branches.
 * Fills LineResult array and computes aggregate metrics.
 */
void run_dc_power_flow(
    int n_nodes,
    int n_lines,
    const Line   *lines,
    const double *P_inject_MW,   /* generation - load at each bus (net)  */
    PowerFlowResult *result
);

/**
 * find_alternate_paths
 * BFS over unfaulted topology from src to dst.
 * Returns up to max_paths paths sorted by ascending total_loss_MW.
 * This is the "self-healing reroute" algorithm.
 */
int find_alternate_paths(
    int n_nodes,
    int n_lines,
    const Line *lines,
    int src,
    int dst,
    double required_MW,
    Path *paths_out,
    int max_paths
);

/**
 * optimal_dispatch
 * Merit-order economic dispatch:
 *   1. Solar (₹0 marginal cost, no carbon)
 *   2. Wind  (₹0 marginal cost, no carbon)
 *   3. Coal  (₹3–4/kWh, ranked by efficiency)
 * Returns dispatch MW for each generator (size n_gen).
 * Constraint: sum(dispatch) >= P_required + P_reserve
 */
void optimal_dispatch(
    int    n_gen,
    const double *capacity_MW,
    const double *marginal_cost,   /* ₹/kWh */
    const int    *renewable,       /* 1 = renewable (priority), 0 = thermal */
    double P_required_MW,
    double P_reserve_pct,          /* e.g. 0.05 = 5% spinning reserve      */
    double *dispatch_MW_out
);

/**
 * bess_dispatch
 * Battery energy storage dispatch logic:
 *   - Charge  when surplus > threshold AND soc < soc_max
 *   - Discharge when deficit > threshold AND soc > soc_min
 * Returns net_MW (positive = discharge, negative = charge).
 * Updates soc_pct in-place.
 */
double bess_dispatch(
    double surplus_MW,        /* positive = excess, negative = deficit */
    double P_max_MW,
    double E_capacity_MWh,
    double *soc_pct,          /* state of charge 0.0–1.0, modified in-place */
    double soc_min,
    double soc_max,
    double efficiency,        /* round-trip: charge uses 1/eff, discharge×eff */
    double dt_h               /* timestep in hours (100ms → 1/36000)          */
);

#ifdef __cplusplus
}
#endif

#endif /* POWER_FLOW_H */
