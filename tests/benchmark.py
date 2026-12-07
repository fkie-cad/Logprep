import csv
import statistics
from typing import ClassVar

from attrs import define


@define(kw_only=True, frozen=True)
class BenchmarkSettings:
    in_benchmark: bool
    output_file: str
    iteration_count: int


class BenchmarkEntry:
    def __init__(self, processor: str, name: str, mode: str, samples_ns: list[int]):
        self.processor = processor
        self.name = name
        self.mode = mode
        self.min_value = min(samples_ns)
        self.max_value = max(samples_ns)
        self.median_value = statistics.median(samples_ns)
        self.mean_value = statistics.mean(samples_ns)

    def get_csv_line(self):
        return (
            self.processor,
            self.name,
            self.mode,
            self.min_value,
            self.max_value,
            self.median_value,
            self.mean_value,
        )


class Benchmark:
    CSV_HEADER = (
        "Processor",
        "Test Case",
        "Mode",
        "Min Duration (ns)",
        "Max Duration (ns)",
        "Median Duration (ns)",
        "Mean Duration (ns)",
    )

    results: ClassVar[list[BenchmarkEntry]] = []

    @staticmethod
    def add_result(processor: str, name: str, mode: str, meassures_ns: list[int]) -> None:
        Benchmark.results.append(BenchmarkEntry(processor, name, mode, meassures_ns))

    @staticmethod
    def write_csv_file(path: str) -> None:
        with open(path, "w") as csvfile:
            writer = csv.writer(csvfile)
            writer.writerow(Benchmark.CSV_HEADER)
            for benchmark in Benchmark.results:
                writer.writerow(benchmark.get_csv_line())
