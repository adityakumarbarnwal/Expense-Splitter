import React, { useMemo } from 'react';
import { User } from 'lucide-react';
import SelectDropdown from './SelectDropdown';

/**
 * MemberDropdown — standardized glassmorphic dropdown for selecting a group member.
 *
 * Wraps SelectDropdown (portal-rendered so sibling elements like textareas
 * never overlap the options list) with member-specific features:
 * - Avatar initials badge
 * - "(You)" indicator for the signed-in user
 * - Disambiguation sublabel (email / short ID) if two members share a name
 * - Supports selecting by either `name` (AI parser) or `id` (expense/settlement forms)
 */
export default function MemberDropdown({
  members = [],
  currentUserId,
  value = '',
  onChange,
  valueKey = 'name', // 'name' | 'id'
  placeholder = 'Select your name (optional)',
  allowClear = true,
  size = 'md',
  ariaLabel = 'Select member',
  disabled = false,
  className = '',
}) {
  const options = useMemo(() => {
    const nameCounts = {};
    members.forEach((m) => {
      const key = (m.name || '').trim().toLowerCase();
      nameCounts[key] = (nameCounts[key] || 0) + 1;
    });

    return members.map((m) => {
      const nameKey = (m.name || '').trim().toLowerCase();
      const hasDuplicateName = (nameCounts[nameKey] || 0) > 1;
      const fallbackId = m.id ? `#${String(m.id).slice(-4)}` : '';
      return {
        value: valueKey === 'id' ? m.id : m.name,
        label: m.name,
        avatarText: (m.name || '?').charAt(0).toUpperCase(),
        badge: m.id === currentUserId ? 'You' : undefined,
        sublabel: hasDuplicateName ? (m.email || fallbackId) : undefined,
      };
    });
  }, [members, currentUserId, valueKey]);

  return (
    <SelectDropdown
      options={options}
      value={value}
      onChange={onChange}
      placeholder={placeholder}
      allowClear={allowClear}
      clearLabel={placeholder}
      searchable="auto"
      searchPlaceholder="Search members…"
      emptyMessage="No members found"
      disabled={disabled}
      size={size}
      ariaLabel={ariaLabel}
      leadingIcon={<User className="w-3 h-3" />}
      className={className}
    />
  );
}
