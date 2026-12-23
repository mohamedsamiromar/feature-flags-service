from django.db import transaction

from apps.audit.services import AuditService
from apps.core.errors import APIError, Error
from apps.flags.services import FlagService
from apps.organizations.services import AccessService
from apps.rules.models import Operator, Rule, to_number
from apps.rules.queries import RuleQuery
from apps.segments.queries import SegmentQuery


class RuleService:
    """Business logic for targeting rules.

    Enforces that the caller can write to the rule's flag through project
    membership (get_queryset restricts reads, but a POST/PUT could otherwise
    write to any flag PK), and invalidates the flag's cached targeting config on
    every mutation. A flag in a project the caller is not a member of surfaces
    as a 404; a member without write role gets a 403.

    Every mutation is audited. A rule is the part of a flag that decides *who*
    gets it, so "the rollout changed at 03:00 and nobody knows why" is exactly
    the question the audit trail exists to answer — a flag whose own record is
    complete but whose targeting is not tells only half the story.
    """

    def create(self, user, validated_data: dict) -> Rule:
        with transaction.atomic():
            flag = validated_data["flag"]
            self._assert_flag_writable(flag, user)
            self._assert_variation_in_flag(flag, validated_data)
            self._assert_segment_exists(flag, validated_data)
            self._assert_attribute_present(validated_data)
            self._assert_numeric_value(validated_data)
            rule = RuleQuery.create(**validated_data)
            FlagService.invalidate_flag_caches(rule.flag)
            AuditService.log(
                user=user,
                action=AuditService.CREATE,
                entity=rule,
                old_value=None,
                new_value=AuditService.snapshot(rule),
            )
            return rule

    def update(self, user, rule: Rule, validated_data: dict) -> Rule:
        with transaction.atomic():
            flag = rule.flag
            self._assert_flag_writable(flag, user)
            # A rule belongs to one flag for life. Moving it would be authorized
            # against the destination only, so a viewer on the source flag could
            # strip its targeting by re-parenting the rule into a project of their
            # own. PUT resends `flag`; the same value is not a change.
            new_flag = validated_data.pop("flag", flag)
            if new_flag.id != flag.id:
                raise APIError(Error.IMMUTABLE_FIELD, extra=["flag"])
            self._assert_variation_in_flag(flag, validated_data, current=rule)
            self._assert_segment_exists(flag, validated_data, current=rule)
            self._assert_attribute_present(validated_data, current=rule)
            self._assert_numeric_value(validated_data, current=rule)

            old_snapshot = AuditService.snapshot(rule)
            for attr, value in validated_data.items():
                setattr(rule, attr, value)
            RuleQuery.save(rule)
            FlagService.invalidate_flag_caches(rule.flag)
            AuditService.log(
                user=user,
                action=AuditService.UPDATE,
                entity=rule,
                old_value=old_snapshot,
                new_value=AuditService.snapshot(rule),
            )
            return rule

    def delete(self, user, rule: Rule) -> None:
        with transaction.atomic():
            self._assert_flag_writable(rule.flag, user)
            flag = rule.flag  # unreachable after delete
            old_snapshot = AuditService.snapshot(rule)
            RuleQuery.delete(rule)
            FlagService.invalidate_flag_caches(flag)
            AuditService.log_delete(user=user, entity=rule, old_value=old_snapshot)

    @staticmethod
    def _assert_flag_writable(flag, user) -> None:
        AccessService.assert_can_write(user, flag.project)

    @staticmethod
    def _assert_variation_in_flag(flag, validated_data: dict, current: Rule = None) -> None:
        """`serve_variation` must be one of this flag's own variations.

        The serializer resolves it against every variation in the database, and
        the engine serves its value verbatim — so without this, pointing a rule
        at another tenant's variation id and evaluating with your own SDK key
        reads that tenant's value.
        """
        variation = validated_data.get(
            "serve_variation", current.serve_variation if current else None
        )
        if variation is not None and variation.flag_id != flag.id:
            raise APIError(Error.VARIATION_NOT_IN_FLAG, extra=["Variation"])

    @staticmethod
    def _assert_segment_exists(flag, validated_data: dict, current: Rule = None) -> None:
        """For a segment rule, `value` holds a segment key rather than a literal.

        Checked here rather than in the serializer because it is a cross-entity
        question (does this key name a segment in *this flag's* project?). A
        typo would otherwise create a rule that silently matches nobody.
        """
        operator = validated_data.get("operator", current.operator if current else None)
        if operator not in Operator.segment_operators():
            return

        key = validated_data.get("value", current.value if current else None)
        if not SegmentQuery.exists_with_key(flag.project, key):
            raise APIError(Error.UNKNOWN_SEGMENT, extra=[key])

    @staticmethod
    def _assert_attribute_present(validated_data: dict, current: Rule = None) -> None:
        """`attribute` is optional only for segment operators.

        The model allows blank so segment rules can omit it; every other
        operator compares a named context attribute and is meaningless without
        one — a blank attribute there would silently match nobody.
        """
        operator = validated_data.get("operator", current.operator if current else None)
        if operator in Operator.segment_operators():
            return

        attribute = validated_data.get("attribute", current.attribute if current else "")
        if not attribute:
            raise APIError(Error.REQUIRED_FIELD)

    @staticmethod
    def _assert_numeric_value(validated_data: dict, current: Rule = None) -> None:
        """`gt`/`lt` compare numbers, so the authored `value` must be one.

        Evaluation fails closed on an operand that will not coerce, so
        `age gt "eighteen"` no longer crashes — but left unchecked it would
        match nobody, forever, with nothing to show why. Rejecting it at write
        time is the same reasoning as `_assert_segment_exists`: a typo must not
        become a rule that quietly does nothing.

        The check runs against the rule as it will be *after* the write, so
        editing a `gt` rule's priority does not sneak past it.
        """
        operator = validated_data.get("operator", current.operator if current else None)
        if operator not in Operator.numeric_operators():
            return

        value = validated_data.get("value", current.value if current else None)
        if to_number(value) is None:
            raise APIError(Error.NON_NUMERIC_COMPARISON, extra=[operator, value])
