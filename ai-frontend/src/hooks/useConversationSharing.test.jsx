import { renderHook } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import useConversationSharing from "./useConversationSharing";

const createConversationShareMock = vi.fn();

vi.mock("../lib/sharedConversationsApi", () => ({
  createConversationShare: (...args) => createConversationShareMock(...args),
}));

describe("useConversationSharing", () => {
  it("opens the share manager only when a conversation can be managed", () => {
    const setShowShareManager = vi.fn();
    const { result } = renderHook(() =>
      useConversationSharing({
        conversationId: 12,
        loading: false,
        messages: [],
        setShowShareManager,
        setToast: vi.fn(),
        t: (key) => key,
      })
    );

    result.current.handleManageConversationShares();

    expect(setShowShareManager).toHaveBeenCalledWith(true);
  });

  it("requires explicit disclosure consent before creating a share", async () => {
    const originalConfirm = window.confirm;
    window.confirm = vi.fn(() => false);
    createConversationShareMock.mockClear();

    try {
      const { result } = renderHook(() =>
        useConversationSharing({
          conversationId: 12,
          loading: false,
          messages: [],
          setShowShareManager: vi.fn(),
          setToast: vi.fn(),
          t: (key) => key,
        })
      );

      await result.current.handleShareConversation();

      expect(window.confirm).toHaveBeenCalledWith("sharing.disclosureConfirm");
      expect(createConversationShareMock).not.toHaveBeenCalled();
    } finally {
      window.confirm = originalConfirm;
    }
  });

  it("rejects protected-share passwords shorter than eight characters", async () => {
    const setToast = vi.fn();
    const originalConfirm = window.confirm;
    const originalPrompt = window.prompt;
    window.confirm = vi.fn(() => true);
    window.prompt = vi.fn(() => "short");
    createConversationShareMock.mockClear();

    try {
      const { result } = renderHook(() =>
        useConversationSharing({
          conversationId: 12,
          loading: false,
          messages: [],
          setShowShareManager: vi.fn(),
          setToast,
          t: (key) => key,
        })
      );

      await result.current.handleShareConversation();

      expect(window.confirm).toHaveBeenNthCalledWith(
        1,
        "sharing.disclosureConfirm"
      );
      expect(window.confirm).toHaveBeenNthCalledWith(
        2,
        "sharing.protectConfirm"
      );
      expect(createConversationShareMock).not.toHaveBeenCalled();
      expect(setToast).toHaveBeenCalledWith({
        message: "sharing.passwordTooShort",
        type: "error",
      });
    } finally {
      window.confirm = originalConfirm;
      window.prompt = originalPrompt;
    }
  });
});
