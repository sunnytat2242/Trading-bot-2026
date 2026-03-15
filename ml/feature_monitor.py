"""
Feature monitoring — IC decay and PSI drift detection.

IC < 0.01 for 60 days → retire feature + retrain
PSI > 10% → reduce size 25%
PSI > 25% → halt + retrain
PSI > 40% → full stop

Usage:
    from ml.feature_monitor import feature_monitor
"""

# TODO: Implement in Phase 2
