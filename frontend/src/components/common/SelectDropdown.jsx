import React, { useState, useRef, useEffect, useCallback, useId, useLayoutEffect } from 'react';
import { createPortal } from 'react-dom';
import { Check, ChevronDown, Search } from 'lucide-react';

/**
 * SelectDropdown — Standardized, portal-rendered glassmorphic dropdown for SplitIt.
 *
 * Matches the AI Expense Entry dropdown design language and renders the options
 * menu into `document.body` via a React portal so sibling elements (like
 * textareas with backdrop-blur) or overflow-hidden cards never overlap or clip it.
 */
export default function SelectDropdown({
  options = [],
  value = '',
  onChange,
  placeholder = 'Select an option',
  allowClear = false,
  clearLabel,
  searchable = 'auto', // 'auto' (>5 options) | true | false
  searchPlaceholder = 'Search…',
  emptyMessage = 'No matching options',
  disabled = false,
  size = 'md', // 'md' | 'sm'
  ariaLabel = 'Select option',
  leadingIcon = null,
  className = '',
}) {
  const [open, setOpen] = useState(false);
  const [search, setSearch] = useState('');
  const [focusedIdx, setFocusedIdx] = useState(-1);
  const [coords, setCoords] = useState({
    top: 0,
    left: 0,
    width: 240,
    openUpward: false,
  });

  const triggerRef = useRef(null);
  const panelRef = useRef(null);
  const listRef = useRef(null);
  const searchRef = useRef(null);
  const uid = useId();

  const showSearch = searchable === true || (searchable === 'auto' && options.length > 5);

  const filtered = search.trim()
    ? options.filter((opt) => {
        const q = search.trim().toLowerCase();
        return (
          opt.label?.toLowerCase().includes(q) ||
          opt.sublabel?.toLowerCase().includes(q) ||
          opt.badge?.toLowerCase().includes(q)
        );
      })
    : options;

  const selectedOption = options.find((opt) => opt.value === value);
  const hasValue = value !== '' && value !== null && value !== undefined && Boolean(selectedOption);

  const updatePosition = useCallback(() => {
    if (!triggerRef.current) return;
    const rect = triggerRef.current.getBoundingClientRect();
    const viewportW = window.innerWidth || 1024;
    const viewportH = window.innerHeight || 768;

    const width = Math.min(Math.max(rect.width, 180), viewportW - 16);
    const left = Math.max(8, Math.min(rect.left, viewportW - width - 8));

    const spaceBelow = viewportH - rect.bottom;
    const spaceAbove = rect.top;
    const openUpward = spaceBelow < 240 && spaceAbove > spaceBelow;

    setCoords({
      top: openUpward ? rect.top - 6 : rect.bottom + 6,
      left,
      width,
      openUpward,
    });
  }, []);

  useLayoutEffect(() => {
    if (!open) return;
    updatePosition();
  }, [open, updatePosition, filtered.length]);

  useEffect(() => {
    if (!open) return;
    const handleReposition = () => updatePosition();
    window.addEventListener('resize', handleReposition);
    window.addEventListener('scroll', handleReposition, true);
    return () => {
      window.removeEventListener('resize', handleReposition);
      window.removeEventListener('scroll', handleReposition, true);
    };
  }, [open, updatePosition]);

  const openDropdown = useCallback(() => {
    if (disabled) return;
    updatePosition();
    setOpen(true);
    setSearch('');
    const selectedIndex = options.findIndex((opt) => opt.value === value);
    setFocusedIdx(selectedIndex >= 0 ? selectedIndex : -1);
    setTimeout(() => {
      if (showSearch && searchRef.current) searchRef.current.focus();
      else listRef.current?.focus();
    }, 30);
  }, [disabled, options, showSearch, updatePosition, value]);

  const closeDropdown = useCallback(() => {
    setOpen(false);
    setSearch('');
    setFocusedIdx(-1);
  }, []);

  const handleSelect = useCallback(
    (nextValue) => {
      onChange?.(nextValue);
      closeDropdown();
      triggerRef.current?.focus();
    },
    [onChange, closeDropdown]
  );

  const handleClear = useCallback(
    (e) => {
      e.stopPropagation();
      onChange?.('');
      closeDropdown();
    },
    [onChange, closeDropdown]
  );

  // Close on outside mousedown
  useEffect(() => {
    if (!open) return;
    const handler = (e) => {
      if (
        !triggerRef.current?.contains(e.target) &&
        !panelRef.current?.contains(e.target)
      ) {
        closeDropdown();
      }
    };
    document.addEventListener('mousedown', handler);
    return () => document.removeEventListener('mousedown', handler);
  }, [open, closeDropdown]);

  // Trigger keyboard navigation
  const handleTriggerKey = (e) => {
    if (e.key === 'Enter' || e.key === ' ' || e.key === 'ArrowDown') {
      e.preventDefault();
      if (!open) openDropdown();
      else setFocusedIdx((i) => Math.min(i + 1, filtered.length - 1));
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      if (!open) openDropdown();
      else setFocusedIdx((i) => Math.max(i - 1, 0));
    } else if (e.key === 'Escape') {
      closeDropdown();
    }
  };

  // List keyboard navigation
  const handleListKey = (e) => {
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      setFocusedIdx((i) => Math.min(i + 1, filtered.length - 1));
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      setFocusedIdx((i) => Math.max(i - 1, allowClear ? -1 : 0));
    } else if (e.key === 'Enter') {
      e.preventDefault();
      if (focusedIdx === -1 && allowClear) {
        handleSelect('');
      } else if (focusedIdx >= 0 && filtered[focusedIdx]) {
        handleSelect(filtered[focusedIdx].value);
      }
    } else if (e.key === 'Escape') {
      e.preventDefault();
      closeDropdown();
      triggerRef.current?.focus();
    } else if (e.key === 'Tab') {
      closeDropdown();
    }
  };

  useEffect(() => {
    if (!open || focusedIdx < 0 || !listRef.current) return;
    const items = listRef.current.querySelectorAll('[data-option-item="true"]');
    items[focusedIdx]?.scrollIntoView?.({ block: 'nearest' });
  }, [focusedIdx, open]);

  const paddingClass = size === 'sm' ? 'px-3 py-2 text-sm' : 'px-3 py-2.5 text-sm';
  const avatarSizeClass = size === 'sm' ? 'w-5 h-5 text-[10px]' : 'w-6 h-6 text-[10px]';

  const triggerLabel = hasValue
    ? `${selectedOption.label}${selectedOption.badge ? ` (${selectedOption.badge})` : ''}`
    : placeholder;

  const panelNode = open ? (
    <div
      ref={panelRef}
      style={{
        position: 'fixed',
        top: coords.top,
        left: coords.left,
        width: coords.width,
        transform: coords.openUpward ? 'translateY(-100%)' : 'none',
        zIndex: 9999,
      }}
      className={[
        'rounded-2xl border border-violet-100/80',
        'bg-white/95 backdrop-blur-xl',
        'shadow-[0_14px_42px_rgba(15,23,42,0.16),0_4px_14px_rgba(99,102,241,0.10)]',
        'overflow-hidden',
        coords.openUpward ? 'origin-bottom' : 'origin-top',
        'animate-dropdown',
      ].join(' ')}
    >
      {showSearch && (
        <div className="p-2 border-b border-slate-100/80">
          <div className="flex items-center gap-2 px-3 py-2 rounded-xl bg-slate-50/90 border border-slate-200/60 focus-within:border-violet-300 transition-colors">
            <Search className="w-3.5 h-3.5 text-slate-400 flex-shrink-0" />
            <input
              ref={searchRef}
              type="text"
              value={search}
              onChange={(e) => {
                setSearch(e.target.value);
                setFocusedIdx(0);
              }}
              onKeyDown={handleListKey}
              placeholder={searchPlaceholder}
              className="flex-1 text-sm bg-transparent outline-none text-slate-700 placeholder:text-slate-400"
            />
          </div>
        </div>
      )}

      <ul
        ref={listRef}
        id={`${uid}-listbox`}
        role="listbox"
        aria-label={ariaLabel}
        tabIndex={showSearch ? -1 : 0}
        onKeyDown={handleListKey}
        className="py-1.5 max-h-60 overflow-y-auto focus:outline-none"
      >
        {allowClear && (
          <li
            role="option"
            aria-selected={!hasValue}
            onClick={() => handleSelect('')}
            className={[
              'flex items-center gap-2.5 px-3 py-2 mx-1.5 rounded-xl cursor-pointer text-sm',
              'transition-colors duration-100',
              !hasValue
                ? 'bg-violet-50 text-violet-700 font-medium'
                : 'text-slate-500 hover:bg-slate-50 hover:text-slate-700',
              focusedIdx === -1 ? 'ring-1 ring-violet-200/70' : '',
            ].join(' ')}
          >
            {leadingIcon && (
              <span className="w-6 h-6 rounded-lg bg-slate-100 flex items-center justify-center flex-shrink-0 text-slate-400">
                {leadingIcon}
              </span>
            )}
            <span className="flex-1 italic truncate">{clearLabel || placeholder}</span>
            {!hasValue && <Check className="w-3.5 h-3.5 text-violet-500 flex-shrink-0" />}
          </li>
        )}

        {filtered.length === 0 ? (
          <li className="px-4 py-3 text-xs text-slate-400 text-center">
            {search.trim() ? `No results for "${search.trim()}"` : emptyMessage}
          </li>
        ) : (
          filtered.map((opt, idx) => {
            const isSelected = opt.value === value;
            const isFocused = focusedIdx === idx;
            const hasAvatar = opt.avatarText !== undefined || opt.icon !== undefined;

            return (
              <li
                key={String(opt.value)}
                data-option-item="true"
                role="option"
                aria-selected={isSelected}
                onClick={() => !opt.disabled && handleSelect(opt.value)}
                className={[
                  'flex items-center gap-2.5 px-3 py-2 mx-1.5 rounded-xl',
                  'transition-colors duration-100 select-none',
                  opt.disabled ? 'opacity-50 cursor-not-allowed' : 'cursor-pointer',
                  isSelected
                    ? 'bg-gradient-to-r from-violet-50 to-indigo-50 text-violet-900'
                    : isFocused
                    ? 'bg-slate-50 text-slate-900'
                    : 'text-slate-700 hover:bg-slate-50 hover:text-slate-900',
                ].join(' ')}
              >
                {hasAvatar && (
                  <span
                    className={[
                      'w-6 h-6 rounded-lg flex-shrink-0 flex items-center justify-center text-[10px] font-black',
                      isSelected
                        ? 'bg-gradient-to-br from-violet-500 to-indigo-600 text-white'
                        : 'bg-slate-100 text-slate-500',
                    ].join(' ')}
                  >
                    {opt.icon ?? opt.avatarText}
                  </span>
                )}

                <div className="flex-1 min-w-0">
                  <p className="text-sm font-medium truncate" title={opt.label}>
                    {opt.label}
                  </p>
                  {opt.sublabel && (
                    <p className="text-[11px] text-slate-400 truncate" title={opt.sublabel}>
                      {opt.sublabel}
                    </p>
                  )}
                </div>

                {opt.badge && (
                  <span className="text-[9px] font-bold uppercase tracking-wide px-1.5 py-0.5 rounded-full bg-violet-100 text-violet-600 flex-shrink-0">
                    {opt.badge}
                  </span>
                )}

                {isSelected && (
                  <Check className="w-3.5 h-3.5 text-violet-600 flex-shrink-0" />
                )}
              </li>
            );
          })
        )}
      </ul>
    </div>
  ) : null;

  return (
    <div className={`relative ${className}`}>
      <button
        ref={triggerRef}
        type="button"
        role="combobox"
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-controls={`${uid}-listbox`}
        aria-label={ariaLabel}
        disabled={disabled}
        onClick={() => (open ? closeDropdown() : openDropdown())}
        onKeyDown={handleTriggerKey}
        className={[
          'w-full flex items-center gap-2 rounded-xl border',
          paddingClass,
          'bg-white/75 backdrop-blur-sm transition-all duration-150 text-left',
          'focus:outline-none focus:ring-2 focus:ring-violet-400/50',
          open
            ? 'border-violet-400 bg-white/95 shadow-[0_0_0_3px_rgba(139,92,246,0.12)]'
            : 'border-indigo-200/60 hover:border-violet-300 hover:bg-white/95',
          disabled ? 'opacity-50 cursor-not-allowed' : 'cursor-pointer',
          !hasValue ? 'text-slate-400' : 'text-slate-800 font-medium',
        ].join(' ')}
      >
        {(hasValue && (selectedOption.avatarText !== undefined || selectedOption.icon !== undefined)) || leadingIcon ? (
          <span
            className={[
              avatarSizeClass,
              'rounded-lg flex-shrink-0 flex items-center justify-center font-black',
              hasValue
                ? 'bg-gradient-to-br from-violet-500 to-indigo-600 text-white'
                : 'bg-slate-100 text-slate-400',
            ].join(' ')}
          >
            {hasValue
              ? selectedOption.icon ?? selectedOption.avatarText
              : leadingIcon}
          </span>
        ) : null}

        <span className="flex-1 truncate">{triggerLabel}</span>

        {allowClear && hasValue && !disabled && (
          <span
            role="button"
            tabIndex={-1}
            onClick={handleClear}
            onKeyDown={(e) => e.key === 'Enter' && handleClear(e)}
            className="w-4 h-4 rounded-full bg-slate-200/80 hover:bg-red-100 text-slate-500
                       hover:text-red-500 flex items-center justify-center flex-shrink-0
                       transition-colors text-xs leading-none"
            aria-label="Clear selection"
          >
            ×
          </span>
        )}

        <ChevronDown
          className={`w-4 h-4 flex-shrink-0 text-slate-400 transition-transform duration-200 ${
            open ? 'rotate-180 text-violet-500' : ''
          }`}
        />
      </button>

      {panelNode && createPortal(panelNode, document.body)}
    </div>
  );
}
