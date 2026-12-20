"""User-supplied CNY rates per million tokens. Never infer prices from model names."""

import json
import re
from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class ModelPrice:
    model: str
    input_cny: str
    output_cny: str
    cached_cny: str | None = None

    @classmethod
    def select(cls, config: str | None, model: str) -> ModelPrice | None:
        if not config:
            return None
        try:
            prices = json.loads(config, parse_float=str, parse_int=str)
            if not isinstance(prices, dict):
                raise TypeError
            selected = None
            for name, rates in prices.items():
                if not isinstance(rates, dict) or rates.keys() - {
                    "input",
                    "output",
                    "cached",
                }:
                    raise ValueError
                price = cls(name, rates["input"], rates["output"], rates.get("cached"))
                if name == model:
                    selected = price
            return selected
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(
                "请检查 LEPUS_PRICES_CNY 的模型名与 input、output、cached 单价"
            ) from exc

    def __post_init__(self):
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("单价必须绑定明确的模型名")
        for rate in self.rates.values():
            if not isinstance(rate, str) or not re.fullmatch(
                r"[0-9]{1,8}(?:\.[0-9]{1,6})?", rate
            ):
                raise ValueError("模型单价应为非负十进制字符串，最多 6 位小数")

    @property
    def rates(self) -> dict[str, str]:
        return {
            "input": self.input_cny,
            "output": self.output_cny,
            "cached": self.input_cny if self.cached_cny is None else self.cached_cny,
        }

    def estimate(self, inputs: int, outputs: int, cached: int | None) -> Decimal | None:
        rate = Decimal(self.input_cny)
        cache = Decimal(self.rates["cached"])
        if cached is None and rate != cache and inputs:
            return None
        hits = cached or 0
        if not 0 <= hits <= inputs or outputs < 0:
            return None
        return (
            (inputs - hits) * rate + hits * cache + outputs * Decimal(self.output_cny)
        ) / 1_000_000
