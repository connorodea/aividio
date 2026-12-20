"""The GraphQL schema is mounted in full and the checked-in SDL is exactly what the code builds."""

import re
import subprocess
import sys
from pathlib import Path

from video_studio.gql.schema import SLICES, build_schema

ROOT = Path(__file__).resolve().parents[1]
SDL = ROOT / "docs" / "graphql" / "schema.graphql"
EXPORTER = ROOT / "scripts" / "export_graphql_schema.py"


def test_checked_in_sdl_matches_the_schema():
    assert SDL.read_text() == str(build_schema())


def _root_fields(sdl: str, type_name: str) -> set[str]:
    body = sdl.split(f"type {type_name} {{", 1)[1].split("\n}", 1)[0]
    return set(re.findall(r"^  (\w+)[(:]", body, re.M))


def test_every_slice_is_mounted_on_the_root_types():
    assert SLICES == (
        "jobs",
        "agent_runs",
        "assets",
        "channels",
        "usage",
        "visual_styles",
        "team",
        "research",
        "dialogues",
        "motion_graphics",
        "intel",
        "music_videos",
        "characters",
        "longform",
        "avatars",
        "voice_cloning",
        "self_avatars",
        "music",
        "link_imports",
        "storyboards",
        "retention_timeline",
    )
    sdl = str(build_schema())
    queries = _root_fields(sdl, "Query")
    assert {
        "job",
        "jobs",
        "agentStatus",
        "assets",
        "channels",
        "account",
        "agentCosts",
        "visualStyles",
        "visualStyle",
        "teamWorkspace",
        "researchSources",
        "dialogue",
        "dialogues",
        "motionGraphicsTemplates",
        "motionGraphicsScenes",
        "motionGraphicsScene",
        "trendReports",
        "trendReport",
        "outlierReports",
        "outlierReport",
        "referenceVideo",
        "researchQuota",
        "musicVideo",
        "musicVideos",
        "characters",
        "photoEffects",
        "referenceProfiles",
        "referenceProfile",
        "formatProfiles",
        "formatProfile",
        "stockAvatars",
        "avatarProviders",
        "avatarScenes",
        "avatarSceneDisclosure",
        "voiceStudioModels",
        "voiceConsentPhrase",
        "customVoices",
        "customVoice",
        "voiceChangeRuns",
        "voiceChangeRun",
        "selfAvatarConsentTemplate",
        "selfAvatars",
        "selfAvatar",
        "selfAvatarConsent",
        "selfAvatarRenders",
        "selfAvatarRender",
        "musicModels",
        "musicTracks",
        "musicTrack",
        "linkImportPlatforms",
        "linkImports",
        "linkImport",
        "linkImportProvenance",
        "storyboard",
        "storyboards",
        "retentionTimelineDefinitions",
        "retentionFormatSpecs",
        "retentionFormatSpec",
        "retentionTimelineSnapshots",
        "retentionTimelineSnapshot",
        "retentionTimelineJobSnapshots",
        "formatEnvelopes",
        "formatEnvelope",
        "opportunityReports",
        "opportunityReport",
    } <= queries
    mutations = _root_fields(sdl, "Mutation")
    assert {
        "cancelJob",
        "createAgentConversation",
        "deleteAsset",
        "createChannel",
        "addAgentNote",
        "createVisualStyle",
        "updateVisualStyle",
        "deleteVisualStyle",
        "updateTeamMemberRole",
        "verifyResearchClaims",
        "checkResearchOriginality",
        "deleteDialogue",
        "createMotionGraphicsScene",
        "updateMotionGraphicsScene",
        "deleteMotionGraphicsScene",
        "researchTrends",
        "deleteTrendReport",
        "discoverOutliers",
        "deleteOutlierReport",
        "deleteMusicVideo",
        "deleteCharacter",
        "deletePhotoEffect",
        "profileReference",
        "deleteReferenceProfile",
        "analyzeReferenceFormat",
        "measureTopicDemand",
        "researchNiche",
        "createCustomAvatar",
        "createAvatarScene",
        "renderAvatarScene",
        "cloneVoice",
        "designVoice",
        "updateCustomVoice",
        "deleteCustomVoice",
        "synthesizeCustomVoice",
        "changeVoice",
        "deleteVoiceChangeRun",
        "deleteSelfAvatar",
        "deleteSelfAvatarRender",
        "estimateMusic",
        "generateMusicTrack",
        "deleteMusicTrack",
        "inspectLinkImport",
        "createLinkImport",
        "captionLinkImport",
        "deleteLinkImport",
        "draftStoryboard",
        "approveStoryboard",
        "compileStoryboard",
        "deleteStoryboard",
        "upsertRetentionFormatSpec",
        "deleteRetentionFormatSpec",
        "mapRetentionTimeline",
        "deleteRetentionTimelineSnapshot",
        "upsertFormatEnvelope",
        "deleteFormatEnvelope",
        "rankOpportunities",
        "deleteOpportunityReport",
    } <= mutations


def test_exporter_writes_the_checked_in_file(tmp_path):
    out = tmp_path / "schema.graphql"
    subprocess.run([sys.executable, str(EXPORTER), str(out)], check=True, cwd=ROOT)
    assert out.read_text() == str(build_schema())
