"""Decision accountability and counter-argumentation for Cogtrix.

This module implements explicit decision accountability and counter-argumentation
for Cogtrix. It helps identify when the system is confidently wrong while having
full capability to act, preventing silent failures and ensuring traceable reasoning.

Core Components:
- PlanGenerator: Generate plans with explicit assumptions and evidence
- CounterPlanEvaluator: Generate counter-plans ("why this might be wrong")
- Decision Justification Layer: Compare plan vs counter-plan, report uncertainty
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TypedDict, Any
from datetime import datetime


class PlanSnapshot(TypedDict):
    """Snapshot of a generated plan with assumptions and evidence."""
    plan: str
    assumptions: list[str]
    evidence: list[str]
    confidence: float  # 0-10 scale
    timestamp: str


class DecisionJustification(TypedDict):
    """Decision justification with plan, counter-plan, and confidence."""
    plan: PlanSnapshot
    counter_plan: str
    flaws: list[str]
    confidence_adjustment: float
    should_proceed: bool
    timestamp: str


@dataclass
class PlanGenerator:
    """Generate plans with explicit assumptions and evidence."""
    
    def generate_plan(self, task: str, context: str = "") -> PlanSnapshot:
        """Generate a plan with explicit assumptions and evidence.
        
        Args:
            task: The task to accomplish
            context: Additional context for the task
            
        Returns:
            PlanSnapshot with plan, assumptions, evidence, and confidence
        """
        # For now, return a placeholder plan
        # In production, this would call the LLM to generate the plan
        
        return PlanSnapshot(
            plan="Placeholder plan for task: " + task,
            assumptions=["Assumption 1", "Assumption 2"],
            evidence=["Evidence 1", "Evidence 2"],
            confidence=7.0,  # Default confidence
            timestamp=self._current_timestamp()
        )
    
    def _extract_assumptions(self, plan: str) -> list[str]:
        """Extract assumptions from plan.
        
        Args:
            plan: The plan to analyze
            
        Returns:
            List of extracted assumptions
        """
        # For now, return placeholder assumptions
        # In production, this would use LLM or NLP to extract assumptions
        return ["Assumption 1", "Assumption 2"]
    
    def _extract_evidence(self, plan: str, context: str) -> list[str]:
        """Extract evidence supporting the plan.
        
        Args:
            plan: The plan to analyze
            context: Additional context for the task
            
        Returns:
            List of extracted evidence
        """
        # For now, return placeholder evidence
        # In production, this would use LLM or NLP to extract evidence
        return ["Evidence 1", "Evidence 2"]
    
    def _calculate_confidence(self, plan: str, assumptions: list[str], evidence: list[str]) -> float:
        """Calculate confidence in the plan based on assumptions and evidence.
        
        Args:
            plan: The plan to evaluate
            assumptions: List of assumptions in the plan
            evidence: List of evidence supporting the plan
            
        Returns:
            Confidence score between 0 and 10
        """
        # Simple heuristic: more evidence = higher confidence
        base_confidence = 5.0
        evidence_bonus = min(5.0, len(evidence) * 0.5)
        assumption_penalty = len(assumptions) * 0.3
        
        return max(0.0, min(10.0, base_confidence + evidence_bonus - assumption_penalty))
    
    def _current_timestamp(self) -> str:
        """Get current timestamp in ISO format.
        
        Returns:
            ISO formatted timestamp string
        """
        return datetime.utcnow().isoformat()


@dataclass
class CounterPlanEvaluator:
    """Evaluate plans by generating counter-arguments."""
    
    def evaluate_plan(self, plan: PlanSnapshot, task: str) -> DecisionJustification:
        """Generate counter-plan and evaluate original plan.
        
        Args:
            plan: The plan to evaluate
            task: The task description
            
        Returns:
            DecisionJustification with counter-plan, flaws, and should_proceed decision
        """
        counter_plan = self._generate_counter_plan(plan, task)
        flaws = self._identify_flaws(plan, counter_plan)
        confidence_adjustment = self._calculate_confidence_adjustment(flaws)
        
        return DecisionJustification(
            plan=plan,
            counter_plan=counter_plan,
            flaws=flaws,
            confidence_adjustment=confidence_adjustment,
            should_proceed=self._should_proceed(confidence_adjustment, plan["confidence"]),
            timestamp=self._current_timestamp()
        )
    
    def _generate_counter_plan(self, plan: PlanSnapshot, task: str) -> str:
        """Generate counter-plan asking "why this might be wrong".
        
        Args:
            plan: The plan to challenge
            task: The task description
            
        Returns:
            Counter-plan as a string
        """
        # For now, return placeholder counter-plan
        # In production, this would call the LLM to generate counter-plan
        
        return (
            f"Counter-plan for: {plan['plan']}\n\n"
            f"Potential issues:\n"
            f"- {plan['assumptions'][0] if plan['assumptions'] else 'Unknown assumption'} may not hold\n"
            f"- Alternative approach not considered"
        )
    
    def _identify_flaws(self, plan: PlanSnapshot, counter_plan: str) -> list[str]:
        """Identify flaws in the original plan from counter-plan.
        
        Args:
            plan: The original plan
            counter_plan: The counter-plan
            
        Returns:
            List of identified flaws
        """
        # For now, return placeholder flaws
        # In production, this would use LLM or NLP to extract flaws
        
        flaws = []
        
        if not plan.get("evidence") or len(plan.get("evidence", [])) == 0:
            flaws.append("No evidence provided for plan")
        
        if plan.get("confidence", 10) < 7.0:
            flaws.append("Low confidence in plan (< 7.0)")
        
        if "Potential issues" in counter_plan:
            flaws.append("Counter-plan identified potential issues")
        
        return flaws
    
    def _calculate_confidence_adjustment(self, flaws: list[str]) -> float:
        """Calculate confidence adjustment based on flaws.
        
        Args:
            flaws: List of identified flaws
            
        Returns:
            Confidence adjustment (negative for flaws, 0 if no flaws)
        """
        if not flaws:
            return 0.0
        
        # Each flaw reduces confidence by 1.0
        return -len(flaws) * 1.0
    
    def _should_proceed(self, confidence_adjustment: float, original_confidence: float) -> bool:
        """Determine if plan should proceed based on confidence.
        
        Args:
            confidence_adjustment: The confidence adjustment from flaws
            original_confidence: The original confidence score
            
        Returns:
            True if plan should proceed, False otherwise
        """
        adjusted_confidence = original_confidence + confidence_adjustment
        return adjusted_confidence >= 7.0  # Minimum confidence threshold
    
    def _current_timestamp(self) -> str:
        """Get current timestamp in ISO format.
        
        Returns:
            ISO formatted timestamp string
        """
        return datetime.utcnow().isoformat()


def extract_decision_justification(agent_response: str) -> dict[str, Any]:
    """Extract decision justification from agent response.
    
    Args:
        agent_response: The agent's response string
        
    Returns:
        Dictionary with decision justification components
    """
    # For now, return placeholder
    # In production, this would parse the agent response for decision components
    
    return {
        "plan": "Placeholder plan",
        "assumptions": ["Placeholder assumption"],
        "counter_plan": "Placeholder counter-plan",
        "flaws": [],
        "confidence": 7.0,
        "should_proceed": True
    }
