/**
 * Frontend tests for ForgotPasswordPage OTP improvements:
 * 1. 30-second resend countdown starts on initial OTP send and disables Resend button
 * 2. Countdown reaches 0 and enables Resend OTP button
 * 3. Successful resend generates new OTP, restarts 30s countdown, clears typed OTP
 * 4. Remaining attempts hidden when 4 or 5 remain (backend sends null)
 * 5. Remaining attempts displayed cleanly for 3, 2, 1, and max-limit notice for 0
 * 6. Navigating away ("Change email" / unmount+remount) clears previous OTP digits
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, act } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import ForgotPasswordPage from '../pages/ForgotPasswordPage';
import { authApi } from '../services/api';

describe('ForgotPasswordPage OTP Resend, Rate Limit Visibility, and Input Clear', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('starts 30s countdown on initial send, hides attempts when >3 remain, and enables resend at 0s', async () => {
    vi.spyOn(authApi, 'forgotPassword').mockResolvedValue({
      message: 'If an account exists for this email, a password-reset OTP has been sent.',
      resend_cooldown_seconds: 30,
      remaining_attempts: null, // 4 left -> hidden
      retry_after_seconds: null,
    });

    vi.spyOn(authApi, 'resendOTP').mockResolvedValue({
      message: 'A new verification code has been sent to your email.',
      resend_cooldown_seconds: 30,
      remaining_attempts: 3, // 3 left -> visible!
      retry_after_seconds: null,
    });

    render(
      <MemoryRouter>
        <ForgotPasswordPage />
      </MemoryRouter>
    );

    vi.useFakeTimers({ shouldAdvanceTime: true });

    fireEvent.change(screen.getByLabelText(/Email address/i), {
      target: { value: 'alice@example.com' },
    });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /Send OTP/i }));
    });

    // Step 2 active with 30s countdown and NO remaining-attempt notice (4 remaining)
    expect(screen.getByRole('button', { name: /Resend OTP in 30s/i })).toBeDisabled();
    expect(screen.queryByTestId('remaining-otp-attempts')).not.toBeInTheDocument();

    // Type partial OTP, then test countdown to 0s
    const otpInput = screen.getByLabelText(/Verification Code/i);
    fireEvent.change(otpInput, { target: { value: '1234' } });
    expect(otpInput).toHaveValue('1234');

    // Advance 30 seconds -> Resend OTP enabled
    await act(async () => {
      vi.advanceTimersByTime(30000);
    });

    const resendBtn = screen.getByRole('button', { name: /^Resend OTP$/i });
    expect(resendBtn).toBeEnabled();

    // Click Resend OTP -> clears previous input, restarts 30s timer, shows "3 OTP requests remaining"
    await act(async () => {
      fireEvent.click(resendBtn);
    });

    expect(screen.getByRole('button', { name: /Resend OTP in 30s/i })).toBeDisabled();
    expect(screen.getByTestId('remaining-otp-attempts')).toHaveTextContent(
      '3 OTP requests remaining in the last 24 hours.'
    );
    expect(screen.getByLabelText(/Verification Code/i)).toHaveValue('');
  });

  it('displays exact messages for 2, 1, and 0 remaining attempts', async () => {
    vi.spyOn(authApi, 'forgotPassword').mockResolvedValue({
      message: 'Sent',
      resend_cooldown_seconds: 0,
      remaining_attempts: 2,
      retry_after_seconds: null,
    });

    const resendMock = vi
      .spyOn(authApi, 'resendOTP')
      .mockResolvedValueOnce({
        message: 'Resent',
        resend_cooldown_seconds: 0,
        remaining_attempts: 1,
        retry_after_seconds: null,
      })
      .mockResolvedValueOnce({
        message: 'Resent last',
        resend_cooldown_seconds: 30,
        remaining_attempts: 0,
        retry_after_seconds: 3600,
      });

    render(
      <MemoryRouter>
        <ForgotPasswordPage />
      </MemoryRouter>
    );

    fireEvent.change(screen.getByLabelText(/Email address/i), {
      target: { value: 'alice@example.com' },
    });
    fireEvent.click(screen.getByRole('button', { name: /Send OTP/i }));

    await waitFor(() => {
      expect(screen.getByTestId('remaining-otp-attempts')).toHaveTextContent(
        '2 OTP requests remaining in the last 24 hours.'
      );
    });

    fireEvent.click(screen.getByRole('button', { name: /^Resend OTP$/i }));
    await waitFor(() => {
      expect(screen.getByTestId('remaining-otp-attempts')).toHaveTextContent(
        'Only 1 OTP request remaining in the last 24 hours.'
      );
    });

    fireEvent.click(screen.getByRole('button', { name: /^Resend OTP$/i }));
    await waitFor(() => {
      expect(screen.getByTestId('otp-max-limit-notice')).toHaveTextContent(
        /You have reached the maximum OTP request limit/i
      );
    });
    expect(screen.getByRole('button', { name: /Limit reached/i })).toBeDisabled();
    expect(resendMock).toHaveBeenCalledTimes(2);
  });

  it('clears entered OTP digits when navigating back via Change email or revisiting page', async () => {
    vi.spyOn(authApi, 'forgotPassword').mockResolvedValue({
      message: 'Sent',
      resend_cooldown_seconds: 30,
      remaining_attempts: null,
      retry_after_seconds: null,
    });

    const { unmount } = render(
      <MemoryRouter>
        <ForgotPasswordPage />
      </MemoryRouter>
    );

    fireEvent.change(screen.getByLabelText(/Email address/i), {
      target: { value: 'alice@example.com' },
    });
    fireEvent.click(screen.getByRole('button', { name: /Send OTP/i }));

    await waitFor(() => {
      expect(screen.getByLabelText(/Verification Code/i)).toBeInTheDocument();
    });

    // User types partial OTP, then navigates away via Change email
    fireEvent.change(screen.getByLabelText(/Verification Code/i), {
      target: { value: '98765' },
    });
    expect(screen.getByLabelText(/Verification Code/i)).toHaveValue('98765');

    fireEvent.click(screen.getByRole('button', { name: /Change email/i }));
    fireEvent.click(screen.getByRole('button', { name: /Send OTP/i }));

    await waitFor(() => {
      expect(screen.getByLabelText(/Verification Code/i)).toHaveValue('');
    });

    // Unmount and revisit fresh
    unmount();
    render(
      <MemoryRouter>
        <ForgotPasswordPage />
      </MemoryRouter>
    );
    fireEvent.change(screen.getByLabelText(/Email address/i), {
      target: { value: 'alice@example.com' },
    });
    fireEvent.click(screen.getByRole('button', { name: /Send OTP/i }));
    await waitFor(() => {
      expect(screen.getByLabelText(/Verification Code/i)).toHaveValue('');
    });
  });
});
