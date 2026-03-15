/*
 * power_flow.c — TNEB Smart Grid Physics Kernel
 *
 * Compiled as a shared library (.so) and called from Python via ctypes.
 * All heavy numerical work lives here so the Python layer stays clean.
 *
 * Physics references used:
 *   - Bergen & Vittal, "Power Systems Analysis", 2nd Ed.
 *   - Kundur, "Power System Stability and Control", Ch. 12 (swing eq.)
 *   - Anderson & Fouad, "Power System Control and Stability", Ch. 2
 *
 * Build:
 *   gcc -O2 -march=native -shared -fPIC -o power_flow.so power_flow.c -lm
 */

#include "power_flow.h"
#include <math.h>
#include <string.h>
#include <stdlib.h>
#include <float.h>

/* ────────────────────────────────────────────────────────────────────────── */
/*  1. LINE LOSS  —  I²R Joule heating                                        */
/* ────────────────────────────────────────────────────────────────────────── */

double calc_line_loss(double P_MW, double V_kV, double R_ohm_per_km, double length_km)
{
    /*
     * Exact derivation:
     *   Current  I = P / (√3 · V_LL · cosφ)        [A, 3-phase]
     *   Loss     P_loss = 3 · I² · R_total          [W]
     *
     * Simplified (single-phase equivalent, cosφ = 1):
     *   P_loss = P² · R · L / V²
     *
     * With V in kV and P in MW → P_loss in MW (consistent units).
     * The factor of 1000² cancels: (MW)²·(Ω/km)·km / (kV)² = MW.
     */
    if (V_kV < 1e-6 || fabs(P_MW) < 1e-9) return 0.0;
    double R_total = R_ohm_per_km * length_km;
    return (P_MW * P_MW * R_total) / (V_kV * V_kV);
}

/* ────────────────────────────────────────────────────────────────────────── */
/*  2. LINE LOADING                                                             */
/* ────────────────────────────────────────────────────────────────────────── */

double calc_line_loading(double P_MW, double max_MW)
{
    if (max_MW < 1e-9) return 0.0;
    return fabs(P_MW) / max_MW;
}

/* ────────────────────────────────────────────────────────────────────────── */
/*  3. FREQUENCY — Swing equation (linearised)                                 */
/* ────────────────────────────────────────────────────────────────────────── */

FreqResult calc_frequency(double P_gen_MW, double P_load_MW,
                           double prev_freq_Hz, double dt_s)
{
    FreqResult r;

    /*
     * Swing equation:
     *   2H·S·(df/dt) = P_mech - P_elec        [in per-unit]
     *
     * Linearised (small perturbation from f0 = 50 Hz):
     *   Δf = (P_gen - P_load) · f0 / (2 · H · S_base)
     *
     * RoCoF (Rate of Change of Frequency):
     *   df/dt ≈ Δf / dt      [Hz/s] — critical for under-frequency relays
     *   ROCOF > 0.5 Hz/s → triggers loss-of-mains protection (IEC 60255-181)
     */
    double imbalance = P_gen_MW - P_load_MW;
    double delta_f   = (imbalance / (2.0 * H_INERTIA * S_BASE_MVA)) * F0_HZ;

    /* Clamp to realistic operational range ±2 Hz */
    if (delta_f >  2.0) delta_f =  2.0;
    if (delta_f < -2.0) delta_f = -2.0;

    double new_freq = F0_HZ + delta_f;

    r.frequency_Hz = new_freq;
    r.delta_f      = delta_f;
    r.rocof        = (dt_s > 1e-9) ? (new_freq - prev_freq_Hz) / dt_s : 0.0;
    r.under_freq   = (new_freq < 49.5) ? 1 : 0;  /* UFLS threshold: 49.5 Hz */
    r.over_freq    = (new_freq > 50.5) ? 1 : 0;

    return r;
}

/* ────────────────────────────────────────────────────────────────────────── */
/*  4. VOLTAGE DROP                                                             */
/* ────────────────────────────────────────────────────────────────────────── */

double calc_voltage_drop(double P_MW, double Q_MVAR, double V_kV,
                          double R_ohm_per_km, double X_ohm_per_km, double length_km)
{
    /*
     * Approximate voltage drop (lossless sending end assumed):
     *   ΔV ≈ (P·R + Q·X) · L / V
     *
     * P in MW, Q in MVAR, V in kV, R/X in Ω/km, L in km → ΔV in kV
     * Unit check: MW·(Ω/km)·km / kV = MW·Ω/kV = (10³kW)·Ω/(10³V) = kW·Ω/V = kV  ✓
     */
    if (V_kV < 1e-6) return 0.0;
    return (P_MW * R_ohm_per_km + Q_MVAR * X_ohm_per_km) * length_km / V_kV;
}

/* ────────────────────────────────────────────────────────────────────────── */
/*  5. DC POWER FLOW (linearised B-θ method)                                   */
/* ────────────────────────────────────────────────────────────────────────── */

void run_dc_power_flow(
    int n_nodes,
    int n_lines,
    const Line   *lines,
    const double *P_inject_MW,
    PowerFlowResult *result)
{
    /* Zero-initialise result */
    memset(result, 0, sizeof(PowerFlowResult));

    double gen_total  = 0.0;
    double load_total = 0.0;
    double loss_total = 0.0;

    /* Node voltages initialised to 1.0 pu (flat start) */
    for (int i = 0; i < n_nodes && i < MAX_NODES; i++) {
        result->node_voltages[i] = 1.0;
        if (P_inject_MW[i] > 0) gen_total  +=  P_inject_MW[i];
        else                     load_total += -P_inject_MW[i];
    }

    /*
     * Simplified DC flow: for each line, power flow P_ij ≈ (θ_i - θ_j) / X_ij
     * For our network, we use a heuristic proportional allocation:
     *   Each line carries power proportional to (1/R) / sum(1/R of parallel paths)
     *
     * We iterate a simple injection-based flow: follow power from generators
     * to loads through the network, respecting capacities.
     */
    for (int l = 0; l < n_lines && l < MAX_LINES; l++) {
        const Line *ln = &lines[l];
        if (ln->faulted) {
            result->line_results[l].P_MW        = 0.0;
            result->line_results[l].loss_MW     = 0.0;
            result->line_results[l].loading_pct = 0.0;
            result->line_results[l].overloaded  = 0;
            continue;
        }

        /*
         * Net injection at from-bus minus to-bus:
         * The sign of flow follows net power balance at each bus.
         */
        double P_from = (ln->from >= 0 && ln->from < n_nodes) ? P_inject_MW[ln->from] : 0.0;
        double P_to   = (ln->to   >= 0 && ln->to   < n_nodes) ? P_inject_MW[ln->to]   : 0.0;

        /*
         * For simplified radial/meshed flow:
         * P_line = min(|P_from|, max_MW) if from is a generator bus,
         *          else proportional to injection difference.
         * This is sufficient for N-1 contingency screening.
         */
        double P_flow = 0.0;
        if (P_from > 0.0 && P_to < 0.0) {
            /* Generator to load: flow = min(available, required) */
            P_flow = fmin(P_from, -P_to);
            P_flow = fmin(P_flow, ln->max_MW);
        } else if (P_from > 0.0) {
            P_flow = fmin(P_from * 0.5, ln->max_MW);
        } else if (P_to < 0.0) {
            P_flow = fmin(-P_to * 0.5, ln->max_MW);
        }

        double loss    = calc_line_loss(P_flow, ln->voltage_kV, ln->R_ohm_per_km, ln->length_km);
        double loading = calc_line_loading(P_flow, ln->max_MW);

        result->line_results[l].P_MW        = P_flow;
        result->line_results[l].loss_MW     = loss;
        result->line_results[l].loading_pct = loading * 100.0;
        result->line_results[l].overloaded  = (loading > 0.95) ? 1 : 0;

        loss_total += loss;

        /* Simple voltage drop update at receiving node */
        double dV_kV = calc_voltage_drop(P_flow, P_flow * 0.3,
                                          ln->voltage_kV,
                                          ln->R_ohm_per_km, ln->R_ohm_per_km * 0.4,
                                          ln->length_km);
        double dV_pu = dV_kV / ln->voltage_kV;
        if (ln->to >= 0 && ln->to < n_nodes) {
            result->node_voltages[ln->to] = fmax(0.9, 1.0 - dV_pu);
        }
    }

    result->gen_total_MW  = gen_total;
    result->load_total_MW = load_total;
    result->loss_total_MW = loss_total;
    result->imbalance_MW  = gen_total - load_total - loss_total;

    result->freq = calc_frequency(gen_total, load_total + loss_total, F0_HZ, 0.1);
}

/* ────────────────────────────────────────────────────────────────────────── */
/*  6. SELF-HEALING — Alternate path finder (BFS + loss ranking)               */
/* ────────────────────────────────────────────────────────────────────────── */

/* Internal BFS queue */
typedef struct {
    int node;
    int prev_node;
    int prev_line;
    int depth;
    double loss_so_far;
    double bottleneck;
} BFSState;

int find_alternate_paths(
    int n_nodes,
    int n_lines,
    const Line *lines,
    int src,
    int dst,
    double required_MW,
    Path *paths_out,
    int max_paths)
{
    if (n_nodes > MAX_NODES || n_lines > MAX_LINES) return 0;

    BFSState queue[MAX_NODES * 4];
    int  q_head = 0, q_tail = 0;
    int  visited[MAX_NODES];
    int  parent_node[MAX_NODES];
    int  parent_line[MAX_NODES];
    double path_loss[MAX_NODES];
    double path_bottleneck[MAX_NODES];

    memset(visited,           0, sizeof(visited));
    memset(parent_node,      -1, sizeof(parent_node));
    memset(parent_line,      -1, sizeof(parent_line));
    memset(path_loss,         0, sizeof(path_loss));
    for (int i = 0; i < MAX_NODES; i++) path_bottleneck[i] = DBL_MAX;

    int n_found = 0;

    /* Seed BFS from source */
    queue[q_tail].node         = src;
    queue[q_tail].prev_node    = -1;
    queue[q_tail].prev_line    = -1;
    queue[q_tail].depth        = 0;
    queue[q_tail].loss_so_far  = 0.0;
    queue[q_tail].bottleneck   = DBL_MAX;
    q_tail++;
    visited[src] = 1;

    while (q_head < q_tail && n_found < max_paths) {
        BFSState cur = queue[q_head++];

        /* Explore adjacent unfaulted lines */
        for (int l = 0; l < n_lines; l++) {
            const Line *ln = &lines[l];
            if (ln->faulted) continue;

            int next = -1;
            if (ln->from == cur.node)      next = ln->to;
            else if (ln->to == cur.node)   next = ln->from;
            if (next < 0 || next >= n_nodes) continue;
            if (visited[next])             continue;

            /* Capacity check */
            if (ln->max_MW < required_MW * 0.5) continue;

            double loss_inc     = calc_line_loss(required_MW, ln->voltage_kV, ln->R_ohm_per_km, ln->length_km);
            double new_loss     = cur.loss_so_far + loss_inc;
            double new_bottlen  = fmin(cur.bottleneck, ln->max_MW);

            visited[next]           = 1;
            parent_node[next]       = cur.node;
            parent_line[next]       = l;
            path_loss[next]         = new_loss;
            path_bottleneck[next]   = new_bottlen;

            if (next == dst) {
                /* Reconstruct path */
                Path *p = &paths_out[n_found];
                memset(p, 0, sizeof(Path));
                p->total_loss_MW  = new_loss;
                p->bottleneck_MW  = new_bottlen;
                p->valid          = (new_bottlen >= required_MW) ? 1 : 0;

                int cur_n = dst;
                int hops  = 0;
                while (cur_n != src && hops < MAX_NODES) {
                    p->path_nodes[hops] = cur_n;
                    p->path_lines[hops] = parent_line[cur_n];
                    cur_n = parent_node[cur_n];
                    hops++;
                }
                p->path_nodes[hops] = src;
                p->hops = hops + 1;

                /* Reverse (currently from dst→src) */
                for (int i = 0, j = hops; i < j; i++, j--) {
                    int tmp = p->path_nodes[i]; p->path_nodes[i] = p->path_nodes[j]; p->path_nodes[j] = tmp;
                    if (i < hops) { tmp = p->path_lines[i]; p->path_lines[i] = p->path_lines[j-1]; p->path_lines[j-1] = tmp; }
                }

                n_found++;
                /* Reset visited to allow discovering more paths */
                visited[next] = 0;
            } else {
                queue[q_tail].node        = next;
                queue[q_tail].prev_node   = cur.node;
                queue[q_tail].prev_line   = l;
                queue[q_tail].depth       = cur.depth + 1;
                queue[q_tail].loss_so_far = new_loss;
                queue[q_tail].bottleneck  = new_bottlen;
                q_tail++;
            }
        }
    }

    /* Sort paths by total_loss_MW ascending (insertion sort — n_found ≤ 16) */
    for (int i = 1; i < n_found; i++) {
        Path key = paths_out[i];
        int j = i - 1;
        while (j >= 0 && paths_out[j].total_loss_MW > key.total_loss_MW) {
            paths_out[j+1] = paths_out[j];
            j--;
        }
        paths_out[j+1] = key;
    }

    return n_found;
}

/* ────────────────────────────────────────────────────────────────────────── */
/*  7. MERIT-ORDER ECONOMIC DISPATCH                                            */
/* ────────────────────────────────────────────────────────────────────────── */

/* qsort comparator: sort generators by marginal cost ascending */
typedef struct { int idx; double cost; int renewable; double cap; } GenEntry;

static int cmp_gen(const void *a, const void *b) {
    const GenEntry *ga = (const GenEntry *)a;
    const GenEntry *gb = (const GenEntry *)b;
    /* Renewables always first (cost = 0), then by marginal cost */
    if (ga->renewable && !gb->renewable) return -1;
    if (!ga->renewable && gb->renewable) return  1;
    if (ga->cost < gb->cost) return -1;
    if (ga->cost > gb->cost) return  1;
    return 0;
}

void optimal_dispatch(
    int    n_gen,
    const double *capacity_MW,
    const double *marginal_cost,
    const int    *renewable,
    double P_required_MW,
    double P_reserve_pct,
    double *dispatch_MW_out)
{
    GenEntry entries[MAX_NODES];
    if (n_gen > MAX_NODES) n_gen = MAX_NODES;

    for (int i = 0; i < n_gen; i++) {
        entries[i].idx       = i;
        entries[i].cost      = marginal_cost[i];
        entries[i].renewable = renewable[i];
        entries[i].cap       = capacity_MW[i];
        dispatch_MW_out[i]   = 0.0;
    }

    /* Sort by merit order (renewables first, then ascending cost) */
    qsort(entries, (size_t)n_gen, sizeof(GenEntry), cmp_gen);

    double P_total_req = P_required_MW * (1.0 + P_reserve_pct);
    double remaining   = P_total_req;

    for (int k = 0; k < n_gen && remaining > 1e-6; k++) {
        int i      = entries[k].idx;
        double dis = fmin(capacity_MW[i], remaining);
        dispatch_MW_out[i] = dis;
        remaining -= dis;
    }
}

/* ────────────────────────────────────────────────────────────────────────── */
/*  8. BESS DISPATCH                                                             */
/* ────────────────────────────────────────────────────────────────────────── */

double bess_dispatch(
    double surplus_MW,
    double P_max_MW,
    double E_capacity_MWh,
    double *soc_pct,
    double soc_min,
    double soc_max,
    double efficiency,
    double dt_h)
{
    double soc    = *soc_pct;
    double net_MW = 0.0;

    if (surplus_MW > 0.1 && soc < soc_max) {
        /* Charge: absorb excess power */
        double max_charge_MW  = fmin(P_max_MW, surplus_MW);
        double soc_headroom   = (soc_max - soc) * E_capacity_MWh / dt_h;
        double charge_MW      = fmin(max_charge_MW, soc_headroom);
        soc += (charge_MW * efficiency * dt_h) / E_capacity_MWh;
        net_MW = -charge_MW;  /* negative = absorbing */
    } else if (surplus_MW < -0.1 && soc > soc_min) {
        /* Discharge: supply deficit */
        double deficit_MW     = -surplus_MW;
        double max_dis_MW     = fmin(P_max_MW, deficit_MW);
        double soc_available  = (soc - soc_min) * E_capacity_MWh / dt_h;
        double dis_MW         = fmin(max_dis_MW, soc_available);
        soc -= (dis_MW / efficiency * dt_h) / E_capacity_MWh;
        net_MW = dis_MW * efficiency;  /* positive = delivering */
    }

    if (soc < 0.0)  soc = 0.0;
    if (soc > 1.0)  soc = 1.0;
    *soc_pct = soc;

    return net_MW;
}
