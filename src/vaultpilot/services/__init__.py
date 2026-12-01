"""Service interfaces with their live (Bungie-backed) and mock implementations.

The tool layer depends only on these protocols, so live and mock back ends are
interchangeable and the tool logic is tested once against both.
"""

from .auth_service import AuthService, LiveAuthService, MockAuthService
from .live_profile import LiveProfileService
from .profile_service import MockProfileService, ProfileService
from .recommendation_engine import (
    MockRecommendationEngine,
    RecommendationEngine,
    RuleBasedRecommendationEngine,
)

__all__ = [
    "AuthService",
    "LiveAuthService",
    "MockAuthService",
    "ProfileService",
    "LiveProfileService",
    "MockProfileService",
    "RecommendationEngine",
    "RuleBasedRecommendationEngine",
    "MockRecommendationEngine",
]
