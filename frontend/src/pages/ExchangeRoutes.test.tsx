import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router";
import { ExchangeInboxRoute } from "./ExchangeInboxRoute";
import { ExchangeMixRoute } from "./ExchangeMixRoute";
import { ExchangeComposeRoute } from "./ExchangeComposeRoute";
import { MixCassette } from "../components/exchange/MixCassette";
import {
  buildExchangeApplePlaylist,
  getAppleDeveloperToken,
  getExchangeInbox,
  getExchangeMix,
  getExchangeThread,
  openExchangeMix,
  type ExchangeMix,
} from "../services/api";
import { useAuth } from "../hooks/useAuth";

// Person-to-person mystery mixes (MysteryMixClub-ucsmr6).

vi.mock("../services/api", async () => {
  const actual = await vi.importActual<typeof import("../services/api")>("../services/api");
  return {
    ...actual,
    getExchangeInbox: vi.fn(),
    getExchangeMix: vi.fn(),
    getExchangeThread: vi.fn(),
    openExchangeMix: vi.fn(),
    getAppleDeveloperToken: vi.fn(),
    buildExchangeApplePlaylist: vi.fn(),
  };
});

vi.mock("../services/musickit", async () => {
  const actual =
    await vi.importActual<typeof import("../services/musickit")>("../services/musickit");
  return {
    ...actual,
    preloadAppleMusic: vi.fn().mockResolvedValue(undefined),
    authorizeAppleMusic: vi.fn().mockResolvedValue("mut"),
  };
});

vi.mock("../hooks/useAuth", () => ({ useAuth: vi.fn() }));

beforeEach(() => {
  vi.mocked(getAppleDeveloperToken).mockResolvedValue({ token: null });
  vi.mocked(useAuth).mockReturnValue({
    status: "authenticated",
    isAuthenticated: true,
    profileStatus: "ready",
    preferredService: null,
    mixExchangeEnabled: true,
  } as unknown as ReturnType<typeof useAuth>);
});

function mix(overrides: Partial<ExchangeMix> = {}): ExchangeMix {
  return {
    id: "mix-1",
    thread_id: "thread-1",
    theme: "rainy sunday",
    note: "for the drive",
    sender: { id: "u-ann", display_name: "Ann" },
    recipient: { id: "u-me", display_name: "Me" },
    recipient_email: null,
    from_me: false,
    opened_at: null,
    created_at: "2026-12-05T12:00:00Z",
    tracks: [
      {
        position: 0,
        isrc: "US1",
        source: null,
        source_url: null,
        title: "Song One",
        artist: "Band",
        album: null,
        album_art_url: null,
        platform_links: { spotify: "https://open.spotify.com/track/1" },
        note: "this one first",
      },
    ],
    youtube_playlist_url: "https://www.youtube.com/watch_videos?video_ids=v1",
    youtube_track_count: 1,
    spotify_status: null,
    spotify_playlist_url: null,
    spotify_track_count: 0,
    apple_playlist: null,
    ...overrides,
  };
}

describe("MixCassette", () => {
  it("writes the theme on the label when it is big enough to read", () => {
    render(<MixCassette theme="rainy sunday" width={240} />);
    expect(screen.getByRole("img", { name: "cassette cover: rainy sunday" })).toBeInTheDocument();
    expect(screen.getByText("rainy sunday")).toBeInTheDocument();
  });

  it("leaves the label blank when small, since the theme is shown beside it", () => {
    render(<MixCassette theme="rainy sunday" width={72} />);
    expect(screen.queryByText("rainy sunday")).not.toBeInTheDocument();
  });
});

describe("ExchangeInboxRoute", () => {
  it("lists threads with new mixes and invites still waiting", async () => {
    vi.mocked(getExchangeInbox).mockResolvedValue({
      threads: [
        {
          id: "thread-1",
          other: { id: "u-ann", display_name: "Ann" },
          last_activity_at: "2026-12-05T12:00:00Z",
          latest_theme: "rainy sunday",
          unopened_count: 1,
          send: {
            can_send: false,
            reason: "unopened",
            message: "open their latest mix to you before sending another.",
          },
        },
      ],
      pending: [
        {
          mix_id: "mix-9",
          recipient_email: "new@example.com",
          theme: "road trip",
          created_at: "2026-12-05T12:00:00Z",
        },
      ],
    });
    render(
      <MemoryRouter>
        <ExchangeInboxRoute />
      </MemoryRouter>,
    );
    expect(await screen.findByText("Ann")).toBeInTheDocument();
    expect(screen.getByText("1 new")).toBeInTheDocument();
    expect(screen.getByText("new@example.com")).toBeInTheDocument();
  });
});

describe("ExchangeMixRoute", () => {
  it("opens a received mix so the recipient can reply", async () => {
    vi.mocked(getExchangeMix).mockResolvedValue(mix());
    vi.mocked(openExchangeMix).mockResolvedValue(mix({ opened_at: "2026-12-05T13:00:00Z" }));
    render(
      <MemoryRouter initialEntries={["/exchange/mixes/mix-1"]}>
        <Routes>
          <Route path="/exchange/mixes/:id" element={<ExchangeMixRoute />} />
        </Routes>
      </MemoryRouter>,
    );
    expect(await screen.findByRole("heading", { name: "rainy sunday" })).toBeInTheDocument();
    expect(openExchangeMix).toHaveBeenCalledWith("mix-1");
    expect(screen.getByText("from Ann")).toBeInTheDocument();
    expect(screen.getByText("this one first")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "spotify" })).toHaveAttribute(
      "href",
      "https://open.spotify.com/track/1",
    );
    expect(screen.getByRole("button", { name: "send one back" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /open playlist in youtube/ })).toHaveAttribute(
      "href",
      "https://www.youtube.com/watch_videos?video_ids=v1",
    );
    expect(screen.getByText("all 1 songs")).toBeInTheDocument();
  });

  it("links the spotify playlist once it is built, and says so while building", async () => {
    vi.mocked(getExchangeMix).mockResolvedValue(
      mix({
        from_me: true,
        spotify_status: "ready",
        spotify_playlist_url: "https://open.spotify.com/playlist/pl1",
        spotify_track_count: 1,
      }),
    );
    const { unmount } = render(
      <MemoryRouter initialEntries={["/exchange/mixes/mix-1"]}>
        <Routes>
          <Route path="/exchange/mixes/:id" element={<ExchangeMixRoute />} />
        </Routes>
      </MemoryRouter>,
    );
    expect(await screen.findByRole("link", { name: /open playlist in spotify/ })).toHaveAttribute(
      "href",
      "https://open.spotify.com/playlist/pl1",
    );
    unmount();

    vi.mocked(getExchangeMix).mockResolvedValue(
      mix({ from_me: true, youtube_playlist_url: null, spotify_status: "building" }),
    );
    render(
      <MemoryRouter initialEntries={["/exchange/mixes/mix-1"]}>
        <Routes>
          <Route path="/exchange/mixes/:id" element={<ExchangeMixRoute />} />
        </Routes>
      </MemoryRouter>,
    );
    expect(await screen.findByText("building…")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /open playlist/ })).not.toBeInTheDocument();
  });

  it("builds the mix into your apple music library", async () => {
    vi.mocked(getAppleDeveloperToken).mockResolvedValue({ token: "dev" });
    vi.mocked(getExchangeMix).mockResolvedValue(mix({ opened_at: "2026-12-05T13:00:00Z" }));
    vi.mocked(buildExchangeApplePlaylist).mockResolvedValue({
      url: "https://music.apple.com/library/playlist/p.MIX",
      name: "MysteryMixClub: rainy sunday",
      track_count: 1,
    });
    render(
      <MemoryRouter initialEntries={["/exchange/mixes/mix-1"]}>
        <Routes>
          <Route path="/exchange/mixes/:id" element={<ExchangeMixRoute />} />
        </Routes>
      </MemoryRouter>,
    );
    expect(await screen.findByText("builds in your library")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /build this playlist in apple music/ }));
    fireEvent.click(screen.getByRole("button", { name: "continue to apple music" }));

    expect(
      await screen.findByRole("link", { name: /open playlist in apple music/ }),
    ).toHaveAttribute("href", "https://music.apple.com/library/playlist/p.MIX");
    expect(buildExchangeApplePlaylist).toHaveBeenCalledWith("mix-1", "mut");
  });

  it("shows no apple row where apple music isn't offered", async () => {
    vi.mocked(getExchangeMix).mockResolvedValue(mix({ opened_at: "2026-12-05T13:00:00Z" }));
    render(
      <MemoryRouter initialEntries={["/exchange/mixes/mix-1"]}>
        <Routes>
          <Route path="/exchange/mixes/:id" element={<ExchangeMixRoute />} />
        </Routes>
      </MemoryRouter>,
    );
    expect(await screen.findByRole("link", { name: /open playlist in youtube/ })).toBeVisible();
    expect(screen.queryByText("builds in your library")).not.toBeInTheDocument();
  });

  it("does not mark your own sent mix as opened", async () => {
    vi.mocked(openExchangeMix).mockClear();
    vi.mocked(getExchangeMix).mockResolvedValue(
      mix({ from_me: true, recipient_email: "bo@example.com" }),
    );
    render(
      <MemoryRouter initialEntries={["/exchange/mixes/mix-1"]}>
        <Routes>
          <Route path="/exchange/mixes/:id" element={<ExchangeMixRoute />} />
        </Routes>
      </MemoryRouter>,
    );
    expect(await screen.findByRole("heading", { name: "rainy sunday" })).toBeInTheDocument();
    expect(openExchangeMix).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "send one back" })).not.toBeInTheDocument();
  });
});

describe("ExchangeComposeRoute", () => {
  it("keeps send off until there are three songs, and shows why a reply is blocked", async () => {
    vi.mocked(getExchangeThread).mockResolvedValue({
      id: "thread-1",
      other: { id: "u-ann", display_name: "Ann" },
      mixes: [],
      shared_songs: [],
      send: {
        can_send: false,
        reason: "unopened",
        message: "open their latest mix to you before sending another.",
      },
    });
    render(
      <MemoryRouter initialEntries={["/exchange/new?thread=thread-1&theme=rainy%20sunday"]}>
        <Routes>
          <Route path="/exchange/new" element={<ExchangeComposeRoute />} />
        </Routes>
      </MemoryRouter>,
    );
    await waitFor(() => expect(screen.getByText("Ann")).toBeInTheDocument());
    expect(
      screen.getByText("open their latest mix to you before sending another."),
    ).toBeInTheDocument();
    expect(screen.getByDisplayValue("rainy sunday")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "send mix" })).toBeDisabled();
  });

  it("says what is still missing while send is off", async () => {
    render(
      <MemoryRouter initialEntries={["/exchange/new"]}>
        <Routes>
          <Route path="/exchange/new" element={<ExchangeComposeRoute />} />
        </Routes>
      </MemoryRouter>,
    );
    expect(
      await screen.findByText("to send, add their email, a theme and 3 more songs."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "send mix" })).toBeDisabled();
  });
});
