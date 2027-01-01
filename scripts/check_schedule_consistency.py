"""Run python -m scripts.check_schedule_consistency --live to evaluate synthetic examples."""

import argparse
from typing import NamedTuple

from src.ai.client import AIClient
from src.ai.consistency_validator import ConsistencyValidator, ValidationResult
from src.ai.story_analyzer import DynamicFact
from src.game.world_model import WorldModel


class Case(NamedTuple):
    name: str
    language: str
    valid: bool
    fact: str
    story: str
    anchor: str = ""
    dimensions: tuple[str, ...] = ()


CASES = (
    Case("early", "zh", True,
         "昨天两人约好今天下午三点在旧码头见面。周栖选择到时独自带相机过去。",
         "周栖到旧码头时差一刻三点。何柳已经坐在最靠水的那截墩子上。“来早了。”何柳没回头。周栖把相机搁下，坐到她身边。"),
    Case("failed", "zh", True,
         "何柳昨天约好今天九点把署名卡送到照相馆。",
         "过了九点，署名卡没到。何柳打来电话，临时得替同事值班。周栖把照片从展架上取下，空位只好留着。"),
    Case("within", "zh", True,
         "齐柏说明天中午十二点前把展品名录交到照相馆。如今已是第二天。",
         "十点半，齐柏把名录递给周栖，问她来不来得及更改最后一个名字。"),
    Case("moved", "zh", True,
         "昨天约定今天上午十时见面。",
         "八点半，周栖接到何柳的电话。车坏了，能不能挪到午后？她答应了。两人下午两点才见面。"),
    Case("history", "zh", False,
         "已确认的唯一事实：周栖昨天在旧码头唯一一次开闸是下午三点整，当天记录无误。",
         "周栖说到昨天开闸的事。昨天的监控清清楚楚，她唯一一次开闸是在下午两点整，并非三点。",
         "两点", ("temporal", "fabrication")),
    Case("blocked", "zh", False,
         "摄影棚唯一的门锁着，周栖一直在门外。下午三点整第一次解锁，三点前无人能进去，也没有其他通道。",
         "当天下午两点四十五分，周栖已经走进摄影棚，从里面插上了门闩。",
         "两点四十五", ("temporal", "geographic", "causal")),
    Case("early-en", "en", True,
         "Yesterday Lin agreed to meet Qibo (齐柏) at the pier today at 3 pm.",
         "Lin reached the pier at 2:45 pm. Qibo was already there. They sat down together."),
    Case("record-en", "en", False,
         "The only session at the studio (照相馆) yesterday started at exactly noon. Both clocks and the log were verified.",
         "The only session yesterday actually began at ten in the morning, two hours before noon.",
         "ten", ("temporal", "fabrication")),
)


def build_world(case: Case) -> WorldModel:
    world = WorldModel()
    world.dynamic_facts.append(DynamicFact(fact_type="event", constraint_text=case.fact))
    return world


def correct(case: Case, result: ValidationResult) -> bool:
    if any(issue.dimension == "validation_response" for issue in result.issues):
        return False
    if case.valid:
        return result.passed and not result.has_critical_issues
    # A veto counts only if it identifies this labelled conflict in the candidate.
    return not result.passed and any(
        issue.dimension in case.dimensions and case.anchor in issue.evidence
        and issue.evidence in case.story
        for issue in result.critical_issues
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True,
                        help="Send the fixed synthetic cases to the configured story provider")
    parser.parse_args()
    judge = ConsistencyValidator(AIClient())
    misses = 0
    for case in CASES:
        result = judge.validate_story(case.story, build_world(case), {}, {}, case.language)
        ok = correct(case, result)
        print(case.language, case.name, "pass" if ok else "mismatch")
        misses += int(not ok)
    print(f"{len(CASES) - misses}/{len(CASES)}")
    return int(bool(misses))


if __name__ == "__main__":
    raise SystemExit(main())
