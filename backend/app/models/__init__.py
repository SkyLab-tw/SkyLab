"""
Models 模組

此模組包含所有資料庫模型定義（DB tables + enums）。
API schemas 已移至 app.schemas 模組。
"""

from sqlmodel import SQLModel

from .ai_api_credential import (
    API_KEY_PREFIX_LENGTH,
    LEGACY_API_KEY_PREFIX_LENGTH,
    AIAPICredential,
)
from .ai_api_request import AIAPIRequest, AIAPIRequestStatus
from .ai_api_usage import USAGE_SOURCE_API_KEY, USAGE_SOURCE_PLATFORM, AIAPIUsage
from .ai_model_limit import AIModelLimit
from .alert_event import AlertEvent, AlertMetric, AlertScope
from .audit_log import AuditAction, AuditLog
from .base import get_datetime_utc
from .batch_provision import (
    BatchProvisionJob,
    BatchProvisionJobStatus,
    BatchProvisionTask,
    BatchProvisionTaskStatus,
)
from .cloudflare_config import CloudflareConfig
from .course_environment import (
    ClassCapacityReservation,
    CourseEnvironment,
    CourseEnvironmentEdge,
    CourseEnvironmentFile,
    CourseEnvironmentNode,
    CourseEnvironmentPublication,
    CourseEnvironmentVersion,
    CourseEnvironmentVersionStatus,
)
from .deletion_request import DeletionRequest, DeletionRequestStatus
from .firewall_layout import FirewallLayout
from .gateway_config import GatewayConfig
from .governance_config import GovernanceConfig
from .ip_allocation import IpAllocation
from .ldap_config import LdapConfig
from .mining_incident import MiningIncident, MiningIncidentStatus
from .nat_rule import NatRule
from .platform_entry_config import PlatformEntryConfig
from .proxmox_config import ProxmoxConfig
from .proxmox_connection import ProxmoxConnection
from .proxmox_node import ProxmoxNode
from .proxmox_storage import ProxmoxStorage
from .push_subscription import PushSubscription, WebPushConfig
from .quick_practice import QuickPracticeSession, QuickPracticeSessionMachine
from .quota_config import QuotaConfig
from .registration_policy import RegistrationPolicy
from .resource import Resource
from .resource_network import ResourceNetwork
from .resource_operation_lease import (
    ResourceOperationLease,
    ResourceOperationLeaseMigrationMarker,
)
from .resource_quota import ResourceQuota
from .resource_share import ResourceShare
from .reverse_proxy_rule import ReverseProxyRule
from .spec_change_request import (
    SpecChangeGpuSide,
    SpecChangeRequest,
    SpecChangeRequestGpu,
    SpecChangeRequestStatus,
    SpecChangeType,
)
from .subnet_config import SubnetBlockedSubnet, SubnetConfig, SubnetDnsServer
from .system_setup import SystemSetup
from .task_record import TaskRecord, TaskRecordStatus
from .teacher_judge_attachment import (
    TeacherJudgeAttachmentStatus,
    TeacherJudgeMessageAttachment,
    TeacherJudgeSessionAttachment,
)
from .teacher_judge_file import TeacherJudgeFile, TeacherJudgeFileStatus
from .teacher_judge_run_batch import TeacherJudgeRunBatch
from .teacher_judge_run_target import TeacherJudgeRunTarget
from .teacher_judge_script_artifact import (
    TeacherJudgeScriptArtifact,
    TeacherJudgeScriptLanguage,
    TeacherJudgeScriptSource,
    TeacherJudgeScriptStatus,
)
from .teacher_judge_script_run import (
    TeacherJudgeScriptRun,
    TeacherJudgeScriptRunStatus,
    TeacherJudgeScriptRunTargetScope,
)
from .teacher_judge_session import (
    TeacherJudgeMessageRole,
    TeacherJudgeMessageType,
    TeacherJudgeSession,
    TeacherJudgeSessionMessage,
    TeacherJudgeSessionStatus,
)
from .teacher_judge_student_reply import TeacherJudgeStudentReply
from .teacher_judge_student_submission import (
    TeacherJudgeStudentSubmission,
    TeacherJudgeSubmissionItem,
)
from .teacher_judge_template_command import TeacherJudgeTemplateCommand
from .teaching_class import (
    INSTRUCTOR_ENROLLMENT_STATUS,
    TeachingClass,
    TeachingClassMachineNode,
    TeachingClassScheduleSlot,
    TeachingClassStatus,
    TeachingClassStudent,
    TeachingClassStudentMachine,
    TeachingClassTaskFile,
    TeachingClassWeek,
)
from .trash import Trashable, TrashFields, get_with_trashed, with_trashed
from .trashed_backup import TrashedBackup
from .user import User, UserBase, UserRole
from .user_feedback import (
    USER_FEEDBACK_ATTACHMENT_MAX_BYTES,
    USER_FEEDBACK_CONTENT_MAX_LENGTH,
    USER_FEEDBACK_CONTENT_MIN_LENGTH,
    USER_FEEDBACK_MAX_ATTACHMENTS,
    UserFeedback,
    UserFeedbackAttachment,
    UserFeedbackCategory,
    UserFeedbackStatus,
)
from .user_group import USER_GROUP_NAME_MAX_LENGTH, UserGroup, UserGroupMember
from .vm_request import VMProvisioningStatus, VMRequest, VMRequestStatus
from .vm_template import (
    TemplateAttachment,
    VMTemplate,
    VMTemplateStatus,
    VMTemplateVisibility,
)
from .wireguard_peer import WireGuardPeer, WireGuardPeerEndpoint

__all__ = [
    # Base
    "SQLModel",
    "get_datetime_utc",
    # User
    "UserBase",
    "User",
    "UserRole",
    "USER_GROUP_NAME_MAX_LENGTH",
    "UserGroup",
    "UserGroupMember",
    # 資源回收桶
    "TrashFields",
    "Trashable",
    "TrashedBackup",
    "get_with_trashed",
    "with_trashed",
    # User Feedback
    "USER_FEEDBACK_ATTACHMENT_MAX_BYTES",
    "USER_FEEDBACK_CONTENT_MAX_LENGTH",
    "USER_FEEDBACK_CONTENT_MIN_LENGTH",
    "USER_FEEDBACK_MAX_ATTACHMENTS",
    "UserFeedback",
    "UserFeedbackAttachment",
    "UserFeedbackCategory",
    "UserFeedbackStatus",
    # AI API
    "API_KEY_PREFIX_LENGTH",
    "LEGACY_API_KEY_PREFIX_LENGTH",
    "AIAPICredential",
    "AIAPIRequest",
    "AIAPIRequestStatus",
    "AIAPIUsage",
    "AIModelLimit",
    "USAGE_SOURCE_API_KEY",
    "USAGE_SOURCE_PLATFORM",
    # Resource
    "Resource",
    "ResourceNetwork",
    "ResourceOperationLease",
    "ResourceOperationLeaseMigrationMarker",
    "ResourceQuota",
    "ResourceShare",
    "QuotaConfig",
    # VM Request
    "VMProvisioningStatus",
    "VMRequest",
    "VMRequestStatus",
    # Audit Log
    "AuditAction",
    "AuditLog",
    # Governance / Alerts
    "AlertEvent",
    "AlertMetric",
    "AlertScope",
    "GovernanceConfig",
    "MiningIncident",
    "MiningIncidentStatus",
    # LDAP
    "LdapConfig",
    # 初始化精靈
    "SystemSetup",
    # Web Push
    "PushSubscription",
    "WebPushConfig",
    # Spec Change Request
    "SpecChangeGpuSide",
    "SpecChangeRequest",
    "SpecChangeRequestGpu",
    "SpecChangeRequestStatus",
    "SpecChangeType",
    # Proxmox Config
    "ProxmoxConfig",
    "ProxmoxConnection",
    # Proxmox Nodes
    "ProxmoxNode",
    # Proxmox Storages
    "ProxmoxStorage",
    # Firewall Layout
    "FirewallLayout",
    # NAT Rules
    "NatRule",
    # Gateway Config
    "GatewayConfig",
    "PlatformEntryConfig",
    # Cloudflare Config
    "CloudflareConfig",
    "CourseEnvironment",
    "CourseEnvironmentEdge",
    "CourseEnvironmentFile",
    "CourseEnvironmentPublication",
    "CourseEnvironmentVersion",
    "CourseEnvironmentVersionStatus",
    "CourseEnvironmentNode",
    "ClassCapacityReservation",
    "QuickPracticeSession",
    "QuickPracticeSessionMachine",
    # Reverse Proxy Rules
    "ReverseProxyRule",
    # Batch Provision
    "BatchProvisionJob",
    "BatchProvisionJobStatus",
    "BatchProvisionTask",
    "BatchProvisionTaskStatus",
    # Subnet & IP Management
    "SubnetBlockedSubnet",
    "SubnetConfig",
    "SubnetDnsServer",
    "IpAllocation",
    "TeacherJudgeFile",
    "TeacherJudgeFileStatus",
    "TeacherJudgeAttachmentStatus",
    "TeacherJudgeMessageAttachment",
    "TeacherJudgeSessionAttachment",
    "TeacherJudgeMessageRole",
    "TeacherJudgeMessageType",
    "TeacherJudgeSession",
    "TeacherJudgeSessionMessage",
    "TeacherJudgeSessionStatus",
    "TeacherJudgeScriptArtifact",
    "TeacherJudgeScriptLanguage",
    "TeacherJudgeScriptRun",
    "TeacherJudgeRunBatch",
    "TeacherJudgeRunTarget",
    "TeacherJudgeScriptRunStatus",
    "TeacherJudgeScriptRunTargetScope",
    "TeacherJudgeScriptSource",
    "TeacherJudgeScriptStatus",
    "TeacherJudgeStudentReply",
    "TeacherJudgeStudentSubmission",
    "TeacherJudgeSubmissionItem",
    "TeacherJudgeTemplateCommand",
    # Deletion Request
    "DeletionRequest",
    "DeletionRequestStatus",
    # VM Template (範本系統 2.0)
    "TemplateAttachment",
    "VMTemplate",
    "VMTemplateStatus",
    "VMTemplateVisibility",
    # Task Record (背景任務)
    "TaskRecord",
    "TaskRecordStatus",
    "INSTRUCTOR_ENROLLMENT_STATUS",
    "TeachingClass",
    "TeachingClassStatus",
    "TeachingClassMachineNode",
    "TeachingClassScheduleSlot",
    "TeachingClassWeek",
    "TeachingClassTaskFile",
    "TeachingClassStudent",
    "TeachingClassStudentMachine",
    "WireGuardPeer",
    "WireGuardPeerEndpoint",
]
