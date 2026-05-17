#include "latency_stats.hpp"

#include <algorithm>
#include <cmath>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <numeric>
#include <stdexcept>

void LatencyStats::record(int64_t latency_ns) {
    samples_.push_back(latency_ns);
    finalized_ = false;
}

void LatencyStats::finalize() {
    sorted_samples_ = samples_;
    std::sort(sorted_samples_.begin(), sorted_samples_.end());
    finalized_ = true;
}

int64_t LatencyStats::min() const {
    return sorted_samples_.empty() ? 0 : sorted_samples_.front();
}

int64_t LatencyStats::max() const {
    return sorted_samples_.empty() ? 0 : sorted_samples_.back();
}

double LatencyStats::mean() const {
    if (samples_.empty()) return 0.0;
    double sum = 0.0;
    for (auto s : samples_) sum += static_cast<double>(s);
    return sum / static_cast<double>(samples_.size());
}

double LatencyStats::stddev() const {
    if (samples_.size() < 2) return 0.0;
    const double m = mean();
    double sq = 0.0;
    for (auto s : samples_) {
        double d = static_cast<double>(s) - m;
        sq += d * d;
    }
    return std::sqrt(sq / static_cast<double>(samples_.size() - 1));
}

int64_t LatencyStats::percentile(double p) const {
    if (sorted_samples_.empty()) return 0;
    if (!finalized_) throw std::logic_error("Call finalize() before percentile()");
    const double frac = p / 100.0;
    const auto   n    = static_cast<double>(sorted_samples_.size() - 1);
    const size_t idx  = static_cast<size_t>(std::round(frac * n));
    return sorted_samples_[std::min(idx, sorted_samples_.size() - 1)];
}

size_t LatencyStats::sample_count() const {
    return samples_.size();
}

void LatencyStats::print_summary(const std::string& name, int n_threads) const {
    std::cout << "\n=== " << name
              << "  threads=" << n_threads
              << "  n=" << samples_.size() << " ===\n";
    std::cout << std::fixed << std::setprecision(3);
    auto row = [](const char* label, double v_ns) {
        std::cout << "  " << std::left << std::setw(8) << label
                  << std::right << std::setw(12) << (v_ns / 1000.0) << " µs\n";
    };
    row("min",    static_cast<double>(min()));
    row("mean",   mean());
    row("p50",    static_cast<double>(percentile(50)));
    row("p95",    static_cast<double>(percentile(95)));
    row("p99",    static_cast<double>(percentile(99)));
    row("p99.9",  static_cast<double>(percentile(99.9)));
    row("max",    static_cast<double>(max()));
    row("stddev", stddev());
}

void LatencyStats::write_csv_samples(const std::string& path,
                                     const std::string& primitive,
                                     int n_threads) const {
    std::ofstream f(path);
    if (!f) throw std::runtime_error("Cannot open: " + path);
    f << "primitive,n_threads,iteration,latency_ns\n";
    for (size_t i = 0; i < samples_.size(); ++i)
        f << primitive << ',' << n_threads << ',' << i << ',' << samples_[i] << '\n';
}

void LatencyStats::write_csv_summary(const std::string& path,
                                     const std::string& primitive,
                                     int n_threads,
                                     bool append) const {
    std::ofstream f(path, append ? std::ios::app : std::ios::out);
    if (!f) throw std::runtime_error("Cannot open: " + path);
    if (!append)
        f << "primitive,n_threads,n_samples,"
             "min_us,mean_us,p50_us,p95_us,p99_us,p999_us,max_us,stddev_us\n";
    f << std::fixed << std::setprecision(3);
    f << primitive << ',' << n_threads << ',' << samples_.size() << ','
      << (min()            / 1000.0) << ','
      << (mean()           / 1000.0) << ','
      << (percentile(50)   / 1000.0) << ','
      << (percentile(95)   / 1000.0) << ','
      << (percentile(99)   / 1000.0) << ','
      << (percentile(99.9) / 1000.0) << ','
      << (max()            / 1000.0) << ','
      << (stddev()         / 1000.0) << '\n';
}
