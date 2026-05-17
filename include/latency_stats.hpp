#pragma once
#include <cstdint>
#include <string>
#include <vector>

class LatencyStats {
public:
    void record(int64_t latency_ns);

    // Sort samples; must be called before any percentile query.
    void finalize();

    int64_t min()        const;
    int64_t max()        const;
    double  mean()       const;
    double  stddev()     const;
    // p in [0.0, 100.0]
    int64_t percentile(double p) const;
    size_t  sample_count()       const;

    void print_summary(const std::string& name, int n_threads) const;

    // Writes header + rows; overwrites file.
    void write_csv_samples(const std::string& path,
                           const std::string& primitive,
                           int n_threads) const;

    // Writes summary row; appends if append=true (caller writes header first run).
    void write_csv_summary(const std::string& path,
                           const std::string& primitive,
                           int n_threads,
                           bool append) const;

private:
    std::vector<int64_t> samples_;        // insertion order; written to samples CSV as-is
    std::vector<int64_t> sorted_samples_; // populated by finalize(); used for percentiles
    bool finalized_ = false;
};
