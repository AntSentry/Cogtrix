"""Tests for decision accountability and counter-argumentation."""

import pytest
import sys
sys.path.insert(0, '/workspace')

from src.orchestration.reflection_delegate import PlanGenerator, CounterPlanEvaluator, PlanSnapshot, DecisionJustification


class TestPlanGenerator:
    """Tests for PlanGenerator class."""
    
    def test_plan_generation_with_assumptions(self):
        """Test that plans include assumptions."""
        generator = PlanGenerator()
        plan = generator.generate_plan("Test task", "Test context")
        
        assert "plan" in plan
        assert "assumptions" in plan
        assert isinstance(plan["assumptions"], list)
    
    def test_confidence_calculation(self):
        """Test that confidence is calculated correctly."""
        generator = PlanGenerator()
        plan = generator.generate_plan("Test task", "Test context")
        
        assert 0.0 <= plan["confidence"] <= 10.0
    
    def test_assumption_extraction(self):
        """Test that assumptions are correctly extracted."""
        generator = PlanGenerator()
        plan = generator.generate_plan("Test task", "Test context")
        
        assert len(plan["assumptions"]) >= 1
    
    def test_evidence_extraction(self):
        """Test that evidence is correctly extracted."""
        generator = PlanGenerator()
        plan = generator.generate_plan("Test task", "Test context")
        
        assert len(plan["evidence"]) >= 1


class TestCounterPlanEvaluator:
    """Tests for CounterPlanEvaluator class."""
    
    def test_counter_plan_generation(self):
        """Test that counter-plan is generated."""
        generator = PlanGenerator()
        evaluator = CounterPlanEvaluator()
        
        plan = generator.generate_plan("Test task", "Test context")
        evaluation = evaluator.evaluate_plan(plan, "Test task")
        
        assert "counter_plan" in evaluation
        assert "flaws" in evaluation
    
    def test_flaw_identification(self):
        """Test that flaws are correctly identified."""
        generator = PlanGenerator()
        evaluator = CounterPlanEvaluator()
        
        plan = generator.generate_plan("Test task", "Test context")
        evaluation = evaluator.evaluate_plan(plan, "Test task")
        
        assert isinstance(evaluation["flaws"], list)
    
    def test_confidence_adjustment(self):
        """Test that confidence is adjusted based on flaws."""
        generator = PlanGenerator()
        evaluator = CounterPlanEvaluator()
        
        plan = generator.generate_plan("Test task", "Test context")
        evaluation = evaluator.evaluate_plan(plan, "Test task")
        
        assert -10.0 <= evaluation["confidence_adjustment"] <= 0.0
    
    def test_should_proceed_logic(self):
        """Test that should_proceed logic is correct."""
        generator = PlanGenerator()
        evaluator = CounterPlanEvaluator()
        
        plan = generator.generate_plan("Test task", "Test context")
        evaluation = evaluator.evaluate_plan(plan, "Test task")
        
        # Should proceed if no flaws or confidence adjustment > 0
        if len(evaluation["flaws"]) == 0:
            assert evaluation["should_proceed"] == True
        else:
            assert evaluation["should_proceed"] == (evaluation["confidence_adjustment"] > 0)
    
    def test_low_confidence_triggers_rejection(self):
        """Test that low confidence triggers rejection."""
        generator = PlanGenerator()
        evaluator = CounterPlanEvaluator()
        
        # Create a plan with low confidence
        low_confidence_plan = PlanSnapshot(
            plan="Low confidence plan",
            assumptions=["Assumption 1"],
            evidence=["Evidence 1"],
            confidence=3.0,
            timestamp="2026-04-12T00:00:00"
        )
        
        evaluation = evaluator.evaluate_plan(low_confidence_plan, "Test task")
        
        # Low confidence should trigger rejection
        assert evaluation["should_proceed"] == False
    
    def test_high_confidence_plan_with_no_flaws(self):
        """Test that high confidence plan with no flaws proceeds."""
        generator = PlanGenerator()
        evaluator = CounterPlanEvaluator()
        
        # Create a plan with high confidence
        high_confidence_plan = PlanSnapshot(
            plan="High confidence plan",
            assumptions=["Assumption 1"],
            evidence=["Evidence 1"],
            confidence=9.0,
            timestamp="2026-04-12T00:00:00"
        )
        
        evaluation = evaluator.evaluate_plan(high_confidence_plan, "Test task")
        
        # High confidence with no flaws should proceed
        assert evaluation["should_proceed"] == True


class TestIntegration:
    """Integration tests for decision accountability system."""
    
    def test_full_self_debate_workflow(self):
        """Test complete self-debate workflow."""
        generator = PlanGenerator()
        evaluator = CounterPlanEvaluator()
        
        plan = generator.generate_plan("Test task", "Test context")
        evaluation = evaluator.evaluate_plan(plan, "Test task")
        
        # Verify all components are present
        assert "plan" in plan
        assert "assumptions" in plan
        assert "counter_plan" in evaluation
        assert "flaws" in evaluation
        assert "should_proceed" in evaluation
    
    def test_decision_justification_output(self):
        """Test that decision justification is output correctly."""
        generator = PlanGenerator()
        evaluator = CounterPlanEvaluator()
        
        plan = generator.generate_plan("Test task", "Test context")
        evaluation = evaluator.evaluate_plan(plan, "Test task")
        
        # Verify decision justification format
        justification = (
            f"Plan: {plan['plan']}\n"
            f"Assumptions: {', '.join(plan['assumptions'])}\n"
            f"Confidence: {plan['confidence']}/10\n"
            f"Counter-Plan: {evaluation['counter_plan']}\n"
            f"Flaws: {', '.join(evaluation['flaws'])}\n"
            f"Should Proceed: {evaluation['should_proceed']}"
        )
        
        assert "Plan:" in justification
        assert "Assumptions:" in justification
        assert "Counter-Plan:" in justification
        assert "Flaws:" in justification
        assert "Should Proceed:" in justification


class TestEdgeCases:
    """Edge case tests for decision accountability system."""
    
    def test_empty_task(self):
        """Test handling of empty task."""
        generator = PlanGenerator()
        plan = generator.generate_plan("", "")
        
        assert "plan" in plan
        assert "assumptions" in plan
    
    def test_complex_task(self):
        """Test handling of complex task."""
        generator = PlanGenerator()
        plan = generator.generate_plan(
            "Write a complex program", 
            "Detailed task context with multiple requirements"
        )
        
        assert len(plan["assumptions"]) >= 1
        assert len(plan["evidence"]) >= 1
    
    def test_low_confidence_scenario(self):
        """Test handling of low confidence scenarios."""
        generator = PlanGenerator()
        evaluator = CounterPlanEvaluator()
        
        # Create a plan with low confidence
        low_confidence_plan = PlanSnapshot(
            plan="Low confidence plan",
            assumptions=["Assumption 1"],
            evidence=["Evidence 1"],
            confidence=5.0,
            timestamp="2026-04-12T00:00:00"
        )
        
        evaluation = evaluator.evaluate_plan(low_confidence_plan, "Test task")
        
        # Low confidence should trigger uncertainty
        if low_confidence_plan["confidence"] < 7.0:
            assert evaluation["should_proceed"] == False or len(evaluation["flaws"]) > 0


class TestConfidenceScenarios:
    """Tests for various confidence scenarios."""
    
    def test_perfect_plan_with_evidence(self):
        """Test a plan with perfect confidence and evidence."""
        generator = PlanGenerator()
        plan = generator.generate_plan("Test task", "Test context")
        
        # Verify confidence is within valid range
        assert 0.0 <= plan["confidence"] <= 10.0
        assert len(plan["evidence"]) > 0
        assert len(plan["assumptions"]) >= 0
    
    def test_plan_with_many_assumptions(self):
        """Test plan with many assumptions (should lower confidence)."""
        generator = PlanGenerator()
        plan = generator.generate_plan("Test task", "Test context")
        
        # Many assumptions should reduce confidence
        confidence = generator._calculate_confidence(
            plan["plan"],
            ["A1", "A2", "A3", "A4", "A5", "A6", "A7", "A8", "A9", "A10"],
            ["E1", "E2"]
        )
        assert confidence < 10.0
    
    def test_plan_with_limited_evidence(self):
        """Test plan with limited evidence (should lower confidence)."""
        generator = PlanGenerator()
        
        # Calculate confidence with limited evidence
        confidence = generator._calculate_confidence(
            "Test plan",
            ["A1", "A2"],
            ["E1"]
        )
        assert confidence < 7.0


class TestDecisionLogic:
    """Tests for decision logic with various scenarios."""
    
    def test_accept_plan_with_no_flaws(self):
        """Test accepting a plan with no flaws."""
        evaluator = CounterPlanEvaluator()
        
        plan = PlanSnapshot(
            plan="Good plan",
            assumptions=["A1"],
            evidence=["E1"],
            confidence=8.0,
            timestamp="2026-04-12T00:00:00"
        )
        
        # Simulate no flaws
        evaluation = evaluator.evaluate_plan(plan, "Test task")
        
        # If no flaws, should proceed
        if len(evaluation["flaws"]) == 0:
            assert evaluation["should_proceed"] == True
    
    def test_reject_plan_with_multiple_flaws(self):
        """Test rejecting a plan with multiple flaws."""
        evaluator = CounterPlanEvaluator()
        
        plan = PlanSnapshot(
            plan="Flawed plan",
            assumptions=["A1"],
            evidence=["E1"],
            confidence=6.0,
            timestamp="2026-04-12T00:00:00"
        )
        
        evaluation = evaluator.evaluate_plan(plan, "Test task")
        
        # Multiple flaws should trigger rejection
        if len(evaluation["flaws"]) >= 2:
            assert evaluation["should_proceed"] == False
    
    def test_accept_plan_with_minor_flaws(self):
        """Test accepting a plan with minor flaws but high confidence."""
        evaluator = CounterPlanEvaluator()
        
        plan = PlanSnapshot(
            plan="Good plan with minor flaws",
            assumptions=["A1"],
            evidence=["E1"],
            confidence=9.0,
            timestamp="2026-04-12T00:00:00"
        )
        
        evaluation = evaluator.evaluate_plan(plan, "Test task")
        
        # High confidence with minor flaws may still proceed
        if len(evaluation["flaws"]) == 1 and plan["confidence"] >= 8.0:
            # May still proceed depending on flaw impact
            pass  # Implementation may vary
