import React, { useState, useEffect, useCallback, useMemo } from 'react';
import { Link } from 'react-router-dom';
import {
  Users, TrendingUp, TrendingDown, DollarSign, Search,
  ArrowRight, CheckCircle2, Filter, RefreshCw
} from 'lucide-react';
import { balancesApi } from '../services/api';
import { LoadingSpinner, ErrorMessage, EmptyState, StatWidget } from '../components/common/UI';
import SelectDropdown from '../components/common/SelectDropdown';

function formatCurrency(amount) {
  return `₹${Math.abs(Number(amount || 0)).toLocaleString('en-IN', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
}

/** Format "Arpit Kumar" -> "Arpit K." for concise breakdown lines */
function shortDisplayName(fullName) {
  const parts = (fullName || '').trim().split(/\s+/);
  if (parts.length <= 1) return parts[0] || 'Friend';
  return `${parts[0]} ${parts[parts.length - 1].charAt(0).toUpperCase()}.`;
}

const avatarColors = [
  'from-indigo-500 to-violet-600',
  'from-emerald-500 to-teal-600',
  'from-orange-500 to-rose-500',
  'from-sky-500 to-blue-600',
  'from-pink-500 to-fuchsia-600',
  'from-amber-500 to-orange-600',
];

function getAvatarColor(name) {
  return avatarColors[(name || 'A').charCodeAt(0) % avatarColors.length];
}

const FILTER_OPTIONS = [
  { value: 'all', label: 'All friends', badge: undefined },
  { value: 'owes_you', label: 'Owes you' },
  { value: 'you_owe', label: 'You owe' },
  { value: 'settled', label: 'Settled up' },
];

function FriendBalanceCard({ friend }) {
  const status = friend.status;
  const net = Number(friend.net_balance ?? 0);
  const shortName = shortDisplayName(friend.friend_name);
  const initial = (friend.friend_name || '?').charAt(0).toUpperCase();
  const hasBreakdown = friend.group_breakdown && friend.group_breakdown.length > 0;

  return (
    <div className="glass-card p-5 transition-all hover:shadow-glass-hover">
      {/* Top row: Avatar + Name (left) & Overall Net Balance (right) */}
      <div className="flex items-center justify-between gap-4">
        <div className="flex items-center gap-3.5 min-w-0">
          {friend.avatar_url ? (
            <img
              src={friend.avatar_url}
              alt={friend.friend_name}
              className="w-11 h-11 rounded-full object-cover flex-shrink-0 ring-2 ring-white shadow-sm"
            />
          ) : (
            <div
              className={`w-11 h-11 rounded-full flex items-center justify-center flex-shrink-0
                          bg-gradient-to-br ${getAvatarColor(friend.friend_name)}
                          text-white font-bold text-base shadow-sm ring-2 ring-white/80`}
            >
              {initial}
            </div>
          )}

          <div className="min-w-0">
            <h3 className="font-bold text-slate-900 text-base truncate" title={friend.friend_name}>
              {friend.friend_name}
            </h3>
            <p className="text-xs text-slate-400 font-medium mt-0.5">
              {friend.shared_group_count} shared group{friend.shared_group_count !== 1 ? 's' : ''}
            </p>
          </div>
        </div>

        {/* Right: Overall Balance */}
        <div className="text-right flex-shrink-0">
          {status === 'owes_you' ? (
            <>
              <p className="text-[11px] font-semibold text-emerald-600">owes you</p>
              <p className="text-lg font-black text-emerald-600 leading-tight">
                {formatCurrency(net)}
              </p>
            </>
          ) : status === 'you_owe' ? (
            <>
              <p className="text-[11px] font-semibold text-orange-600">you owe</p>
              <p className="text-lg font-black text-orange-600 leading-tight">
                {formatCurrency(net)}
              </p>
            </>
          ) : (
            <>
              <p className="text-[11px] font-semibold text-slate-400">settled up</p>
              <p className="text-base font-bold text-slate-400 leading-tight">₹0.00</p>
            </>
          )}
        </div>
      </div>

      {/* Group-wise Breakdown with subtle connecting tree lines */}
      {hasBreakdown && (
        <ul className="mt-3.5 ml-5 pl-4 border-l-2 border-indigo-100 space-y-2">
          {friend.group_breakdown.map((grp) => {
            const grpNet = Number(grp.net_balance);
            const friendOwesYou = grpNet > 0;
            return (
              <li key={grp.group_id} className="relative flex items-center justify-between gap-3 text-sm">
                {/* Horizontal connector tick */}
                <span
                  aria-hidden="true"
                  className="absolute -left-4 top-1/2 -translate-y-1/2 w-3 h-[2px] bg-indigo-100"
                />
                <p className="text-slate-600 min-w-0 leading-snug">
                  {friendOwesYou ? (
                    <>
                      {shortName} owes you{' '}
                      <span className="font-bold text-emerald-600">{formatCurrency(grpNet)}</span>
                      {' '}for{' '}
                    </>
                  ) : (
                    <>
                      You owe {shortName}{' '}
                      <span className="font-bold text-orange-600">{formatCurrency(grpNet)}</span>
                      {' '}for{' '}
                    </>
                  )}
                  <Link
                    to={`/groups/${grp.group_id}/balances`}
                    className="font-semibold text-slate-800 hover:text-brand-600 hover:underline transition-colors"
                  >
                    {grp.group_name}
                  </Link>
                </p>
                <Link
                  to={`/groups/${grp.group_id}/balances`}
                  className="text-xs text-slate-400 hover:text-brand-600 flex items-center gap-0.5 flex-shrink-0 transition-colors"
                  title={`Open ${grp.group_name} balances`}
                >
                  <ArrowRight className="w-3.5 h-3.5" />
                </Link>
              </li>
            );
          })}
        </ul>
      )}

      {!hasBreakdown && status === 'settled' && (
        <div className="mt-3 ml-5 pl-4 border-l-2 border-slate-100">
          <p className="text-xs text-slate-400 flex items-center gap-1.5">
            <CheckCircle2 className="w-3.5 h-3.5 text-slate-300" />
            All settled across {friend.shared_group_count} shared group{friend.shared_group_count !== 1 ? 's' : ''}
          </p>
        </div>
      )}
    </div>
  );
}

export default function FriendsPage() {
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState(null);
  const [search, setSearch] = useState('');
  const [statusFilter, setStatusFilter] = useState('all');

  const fetchFriendBalances = useCallback(async (isRefresh = false) => {
    try {
      setError(null);
      if (isRefresh) setRefreshing(true);
      const res = await balancesApi.getFriendBalances();
      setData(res);
    } catch (err) {
      setError(err.message || 'Failed to load friend balances');
    } finally {
      setLoading(false);
      setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    fetchFriendBalances(false);
  }, [fetchFriendBalances]);

  const friends = useMemo(() => data?.friends || [], [data]);

  const filteredFriends = useMemo(() => {
    return friends.filter((f) => {
      if (statusFilter !== 'all' && f.status !== statusFilter) return false;
      if (search.trim()) {
        const q = search.trim().toLowerCase();
        const matchesName = f.friend_name?.toLowerCase().includes(q);
        const matchesGroup = f.group_breakdown?.some((g) =>
          g.group_name?.toLowerCase().includes(q)
        );
        return matchesName || matchesGroup;
      }
      return true;
    });
  }, [friends, statusFilter, search]);

  if (loading) return <LoadingSpinner message="Calculating friend balances..." />;
  if (error) return <ErrorMessage message={error} onRetry={() => fetchFriendBalances(false)} />;

  const youAreOwed = Number(data?.total_you_are_owed ?? 0);
  const youOwe = Number(data?.total_you_owe ?? 0);
  const net = Number(data?.net_balance ?? 0);

  return (
    <div className="space-y-6 fade-up">
      {/* Header */}
      <div className="flex items-center justify-between gap-4 flex-wrap">
        <div>
          <h1 className="text-3xl font-black text-slate-900">Friends</h1>
          <p className="text-slate-500 mt-1 font-medium">
            Consolidated balances across all shared groups
          </p>
        </div>
        <button
          type="button"
          onClick={() => fetchFriendBalances(true)}
          disabled={refreshing}
          className="btn-secondary flex items-center gap-2 text-sm"
        >
          <RefreshCw className={`w-4 h-4 ${refreshing ? 'animate-spin' : ''}`} />
          Refresh
        </button>
      </div>

      {/* Overall Summary Widgets */}
      <div className="grid grid-cols-1 sm:grid-cols-3 gap-4">
        <StatWidget
          icon={<TrendingUp className="w-5 h-5 text-emerald-600" />}
          label="Friends Owe You"
          value={formatCurrency(youAreOwed)}
          sublabel="Net receivable"
          colorClass="bg-emerald-100/80"
        />
        <StatWidget
          icon={<TrendingDown className="w-5 h-5 text-orange-600" />}
          label="You Owe Friends"
          value={formatCurrency(youOwe)}
          sublabel="Net payable"
          colorClass="bg-orange-100/80"
        />
        <StatWidget
          icon={
            <DollarSign
              className={`w-5 h-5 ${
                net > 0.005 ? 'text-emerald-600' : net < -0.005 ? 'text-orange-600' : 'text-slate-500'
              }`}
            />
          }
          label="Overall Net"
          value={`${net > 0.005 ? '+' : net < -0.005 ? '-' : ''}${formatCurrency(net)}`}
          sublabel={
            net > 0.005 ? 'You get back overall' : net < -0.005 ? 'You owe overall' : 'All settled up'
          }
          colorClass={
            net > 0.005 ? 'bg-emerald-100/80' : net < -0.005 ? 'bg-orange-100/80' : 'bg-slate-100/80'
          }
        />
      </div>

      {/* Empty State when user has no friends across groups */}
      {friends.length === 0 ? (
        <EmptyState
          icon="🤝"
          title="No friends with shared groups yet"
          description="Add members to your groups on the Groups page to see consolidated friend-wise balances here."
          action={
            <Link to="/groups" className="btn-primary inline-flex items-center gap-2">
              <Users className="w-4 h-4" /> Go to Groups
            </Link>
          }
        />
      ) : (
        <>
          {/* Search & Standardized Filter Dropdown */}
          <div className="flex flex-col sm:flex-row gap-3">
            <div className="relative flex-1">
              <Search className="w-4 h-4 text-slate-400 absolute left-3.5 top-1/2 -translate-y-1/2 pointer-events-none" />
              <input
                type="text"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder="Search by friend or group name…"
                className="input pl-10"
              />
            </div>
            <div className="w-full sm:w-56">
              <SelectDropdown
                options={FILTER_OPTIONS}
                value={statusFilter}
                onChange={setStatusFilter}
                placeholder="Filter balances"
                searchable={false}
                allowClear={false}
                leadingIcon={<Filter className="w-3.5 h-3.5" />}
                ariaLabel="Filter friend balances"
              />
            </div>
          </div>

          {/* Friends List */}
          {filteredFriends.length === 0 ? (
            <div className="glass-card p-10 text-center">
              <p className="text-slate-500 font-medium text-sm">
                No friends match your current filter.
              </p>
              <button
                type="button"
                onClick={() => {
                  setSearch('');
                  setStatusFilter('all');
                }}
                className="btn-secondary text-xs mt-3"
              >
                Clear filters
              </button>
            </div>
          ) : (
            <div className="space-y-4">
              {filteredFriends.map((friend) => (
                <FriendBalanceCard key={friend.friend_id} friend={friend} />
              ))}
            </div>
          )}
        </>
      )}
    </div>
  );
}
