/**
 * Tests for SplitIt updates:
 * 1. API timeout restriction (30,000ms) removed
 * 2. Portal-based standardized dropdown (SelectDropdown / MemberDropdown) + overlap fix
 * 3. Dashboard Recent Transactions displays group names (+ missing group fallback)
 * 4. FriendsPage consolidated balances & group-wise breakdown + filtering
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import apiClient, { dashboardApi, balancesApi, groupsApi } from '../services/api';
import MemberDropdown from '../components/common/MemberDropdown';
import NaturalLanguageInput from '../components/ai/NaturalLanguageInput';
import DashboardPage from '../pages/DashboardPage';
import FriendsPage from '../pages/FriendsPage';
import GroupDetailPage from '../pages/GroupDetailPage';

vi.mock('../contexts/AuthContext', () => ({
  useAuth: () => ({
    user: { id: 'u1', name: 'Aditya Barnwal', email: 'aditya@example.com' },
    loading: false,
  }),
}));

describe('API timeout configuration', () => {
  it('removes the 30,000ms global client timeout restriction and uses same-origin /api/v1 baseURL', () => {
    expect(apiClient.defaults.timeout).toBe(0);
    expect(apiClient.defaults.baseURL).toBe('/api/v1');
    expect(apiClient.defaults.withCredentials).toBe(true);
  });
});

describe('MemberDropdown & Portal Overlap Fix', () => {
  const members = [
    { id: 'u1', name: 'Aditya' },
    { id: 'u2', name: 'Rahul' },
    { id: 'u3', name: 'Aman' },
    { id: 'u4', name: 'Priya' },
    { id: 'u5', name: 'Kiran' },
    { id: 'u6', name: 'Sneha' },
  ];

  it('renders options menu via portal in document.body so sibling inputs never overlap it', () => {
    const onChange = vi.fn();
    const { container } = render(
      <MemberDropdown
        members={members}
        currentUserId="u1"
        value="Aditya"
        onChange={onChange}
      />
    );

    const trigger = screen.getByRole('combobox');
    fireEvent.click(trigger);

    const listbox = screen.getByRole('listbox');
    expect(listbox).toBeInTheDocument();
    // Portal check: listbox must NOT be a descendant of the local component container
    expect(container.contains(listbox)).toBe(false);
    expect(document.body.contains(listbox)).toBe(true);
    // Parent wrapper has z-index 9999 for layering above sibling elements
    expect(listbox.parentElement.style.zIndex).toBe('9999');

    // Search filters options
    const searchInput = screen.getByPlaceholderText('Search members…');
    fireEvent.change(searchInput, { target: { value: 'Rah' } });
    expect(screen.getByText('Rahul')).toBeInTheDocument();
    expect(screen.queryByText('Sneha')).not.toBeInTheDocument();

    // Selecting option invokes onChange and closes menu
    fireEvent.click(screen.getByText('Rahul'));
    expect(onChange).toHaveBeenCalledWith('Rahul');
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument();
  });

  it('closes on Escape and preserves "(You)" badge in NaturalLanguageInput', () => {
    render(
      <NaturalLanguageInput
        groupId="g1"
        members={members}
        currentUser={{ id: 'u1', name: 'Aditya' }}
        onParsed={vi.fn()}
        onCancel={vi.fn()}
      />
    );

    const trigger = screen.getByRole('combobox');
    expect(trigger).toHaveTextContent('Aditya (You)');
    fireEvent.click(trigger);
    expect(screen.getByRole('listbox')).toBeInTheDocument();

    fireEvent.keyDown(screen.getByPlaceholderText('Search members…'), { key: 'Escape' });
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument();
  });
});

describe('DashboardPage Recent Transactions Group Names', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it('displays group names on recent transactions and handles missing group gracefully', async () => {
    vi.spyOn(dashboardApi, 'get').mockResolvedValue({
      total_groups: 2,
      you_owe: 0,
      you_are_owed: 500,
      net_balance: 500,
      groups: [
        { id: 'g1', name: 'Flatmates', member_count: 3, created_at: '2026-10-01T00:00:00Z', user_net_balance: 500 },
      ],
      recent_expenses: [
        {
          id: 'e1',
          group_id: 'g1',
          group_name: 'Flatmates',
          description: 'Groceries',
          amount: 450,
          payer_id: 'u1',
          payer_name: 'Aditya',
          participants: [],
          created_at: '2026-11-01T00:00:00Z',
          updated_at: '2026-11-01T00:00:00Z',
        },
        {
          id: 'e2',
          group_id: 'deleted-g',
          group_name: null,
          description: 'Mystery Taxi',
          amount: 200,
          payer_id: 'u2',
          payer_name: 'Rahul',
          participants: [],
          created_at: '2026-11-02T00:00:00Z',
          updated_at: '2026-11-02T00:00:00Z',
        },
      ],
    });

    render(
      <MemoryRouter>
        <DashboardPage />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByText('Groceries')).toBeInTheDocument();
    });

    // Both "Your Groups" and "Recent Expenses" can contain "Flatmates"
    expect(screen.getAllByText('Flatmates').length).toBeGreaterThanOrEqual(2);
    expect(screen.getByText('Mystery Taxi')).toBeInTheDocument();
    expect(screen.getByText('Deleted group')).toBeInTheDocument();
  });
});

describe('FriendsPage Consolidated Balances', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it('displays overall friend balances, group-wise breakdown, and filter dropdown', async () => {
    vi.spyOn(balancesApi, 'getFriendBalances').mockResolvedValue({
      friends: [
        {
          friend_id: 'f1',
          friend_name: 'Arpit Kumar',
          friend_email: 'arpit@example.com',
          avatar_url: null,
          net_balance: 431.35,
          status: 'owes_you',
          shared_group_count: 2,
          group_breakdown: [
            { group_id: 'g1', group_name: 'Flatmates', net_balance: 385.12 },
            { group_id: 'g3', group_name: 'Friends', net_balance: 46.23 },
          ],
        },
        {
          friend_id: 'f2',
          friend_name: 'Rohit Dutta',
          friend_email: 'rohit@example.com',
          avatar_url: null,
          net_balance: -500.0,
          status: 'you_owe',
          shared_group_count: 1,
          group_breakdown: [
            { group_id: 'g2', group_name: 'Trip', net_balance: -500.0 },
          ],
        },
        {
          friend_id: 'f3',
          friend_name: 'Priya Nair',
          friend_email: 'priya@example.com',
          avatar_url: null,
          net_balance: 0,
          status: 'settled',
          shared_group_count: 1,
          group_breakdown: [],
        },
      ],
      total_you_are_owed: 431.35,
      total_you_owe: 500.0,
      net_balance: -68.65,
    });

    render(
      <MemoryRouter>
        <FriendsPage />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByText('Arpit Kumar')).toBeInTheDocument();
    });

    expect(screen.getByText('Rohit Dutta')).toBeInTheDocument();
    expect(screen.getByText('Priya Nair')).toBeInTheDocument();

    // Group breakdown lines
    expect(screen.getByRole('link', { name: 'Flatmates' })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Friends' })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Trip' })).toBeInTheDocument();
    expect(screen.getAllByText(/Arpit K\. owes you/i)).toHaveLength(2);
    expect(screen.getByText(/You owe Rohit D\./i)).toBeInTheDocument();

    // Standardized filter dropdown filters by status
    fireEvent.click(screen.getByRole('combobox', { name: /Filter friend balances/i }));
    fireEvent.click(screen.getByText('You owe'));
    expect(screen.getByText('Rohit Dutta')).toBeInTheDocument();
    expect(screen.queryByText('Arpit Kumar')).not.toBeInTheDocument();
    expect(screen.queryByText('Priya Nair')).not.toBeInTheDocument();
  });
});

describe('GroupDetailPage Leave Group Balance Restriction', () => {
  const sampleGroup = {
    id: 'g1',
    name: 'Flatmates',
    description: 'Apartment',
    created_by: 'u2',
    members: [
      { id: 'u2', name: 'Priya Nair', email: 'priya@example.com' },
      { id: 'u1', name: 'Aditya Barnwal', email: 'aditya@example.com' },
      { id: 'u3', name: 'Arpit Kumar', email: 'arpit@example.com' },
    ],
    member_count: 3,
    created_at: '2026-10-01T00:00:00Z',
    updated_at: '2026-10-01T00:00:00Z',
  };

  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it('blocks leaving when outstanding balances exist and displays member breakdown + settle link', async () => {
    vi.spyOn(groupsApi, 'get').mockResolvedValue(sampleGroup);
    vi.spyOn(groupsApi, 'getLeaveStatus').mockResolvedValue({
      can_leave: false,
      is_creator: false,
      group_id: 'g1',
      group_name: 'Flatmates',
      outstanding_balances: [
        { member_id: 'u3', member_name: 'Arpit Kumar', direction: 'you_owe', amount: 500 },
        { member_id: 'u2', member_name: 'Priya Nair', direction: 'owes_you', amount: 500 },
      ],
    });
    const removeSpy = vi.spyOn(groupsApi, 'removeMember').mockResolvedValue(undefined);

    render(
      <MemoryRouter initialEntries={['/groups/g1']}>
        <Routes>
          <Route path="/groups/:groupId" element={<GroupDetailPage />} />
        </Routes>
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Leave Group/i })).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole('button', { name: /Leave Group/i }));

    await waitFor(() => {
      expect(screen.getByRole('alert')).toBeInTheDocument();
    });

    expect(screen.getByText(/You cannot leave this group because you still have outstanding balances/i)).toBeInTheDocument();
    expect(screen.getByText(/You owe ₹500\.00/i)).toBeInTheDocument();
    expect(screen.getByText(/Owes you ₹500\.00/i)).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /Go to Balances & Settle/i })).toHaveAttribute('href', '/groups/g1/balances');
    expect(removeSpy).not.toHaveBeenCalled();
  });

  it('allows leaving when settled and navigates to /groups after confirmation', async () => {
    vi.spyOn(groupsApi, 'get').mockResolvedValue(sampleGroup);
    vi.spyOn(groupsApi, 'getLeaveStatus').mockResolvedValue({
      can_leave: true,
      is_creator: false,
      group_id: 'g1',
      group_name: 'Flatmates',
      outstanding_balances: [],
    });
    const removeSpy = vi.spyOn(groupsApi, 'removeMember').mockResolvedValue(undefined);
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true);

    render(
      <MemoryRouter initialEntries={['/groups/g1']}>
        <Routes>
          <Route path="/groups/:groupId" element={<GroupDetailPage />} />
          <Route path="/groups" element={<div>Groups Landing</div>} />
        </Routes>
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Leave Group/i })).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole('button', { name: /Leave Group/i }));

    await waitFor(() => {
      expect(confirmSpy).toHaveBeenCalled();
      expect(removeSpy).toHaveBeenCalledWith('g1', 'u1');
      expect(screen.getByText('Groups Landing')).toBeInTheDocument();
    });
  });
});
