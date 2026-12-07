# Widgets in the UI

How the geenii web UI (`geenii-ui`, a separate repository) renders `widget`
content parts, and how to add your own widgets to it. For the content part
format, how to send a widget, and the `data` of every built-in widget, see
[Widgets](../developer-guide/widgets.md) in the developer guide.

Paths below are relative to `geenii-ui/src/components/xchat/`. The content
part is mirrored in TypeScript as `WidgetContent` in `chat.types.ts`.

## How the UI renders a widget

`WidgetPart` (`parts/widget-parts.tsx`) is the renderer for the `widget`
content type:

1. It looks `name` up in the widgets passed to `<ChatProvider widgets={…}>`,
   then in the built-in `defaultWidgets` (`parts/widgets/index.ts`). So an app
   can add widgets and override built-ins.
2. A known widget is rendered with `{ data, part, message }`
   (`WidgetRendererProps`); `data` is `null` when the part has none.
3. An unknown widget renders `text` as markdown; without `text` it shows
   `[widget: <name>]` and the data as JSON.
4. If `heading` is set, it is shown as a small muted header above 2 or 3.

Each widget is wrapped in an error boundary (`WidgetErrorBoundary`). If it
throws while rendering, for example on malformed data, the message shows the
fallback from step 3 with a note "Widget <name> could not be displayed", and
the error is logged with `console.warn`. The rest of the chat is not affected.
The boundary resets when the part changes, so a later update with valid data
renders normally. Errors in event handlers, timers or async code (say, a click
handler) are not caught by the boundary; widgets handle those themselves.

**System messages with a widget** are rendered as full-width cards instead of
the small centered notices used for plain text system messages
(`chat-message.tsx`). The card is tinted by `level`; `warning` and `error`
cards show the level icon, `info` cards show none.

The built-in widgets live in `parts/widgets/`, one file per widget, and need
no extra dependencies. The layout widgets (`geenii.tabs`, `geenii.grid`,
`geenii.accordion`) render their children with `ChildContent`
(`parts/widgets/child-content.tsx`): a nested `widget` goes through
`WidgetPart` like a top-level one; otherwise `text` is shown as markdown. Use
it for your own layout widgets too.

## Desktop app (Tauri)

The CSP in `geenii-ui/src-tauri/tauri.conf.json` limits what widgets can
reach. `frame-src` only allows the app and the geenii server, so
`geenii.iframe` cannot show external pages there (its "Open" button still
works). `connect-src` allows `https:` and the geenii server, so
`geenii.postbutton` cannot post to other plain `http:` hosts.

## Adding a widget

### In an app (custom widgets)

Pass a map of name → component to the provider. The map is added to the
built-ins and wins over them:

```tsx
import { ChatProvider, WidgetRendererProps } from '@/components/xchat'

type WeatherData = { city: string; temp: number }

const WeatherWidget = ({ data }: WidgetRendererProps<WeatherData | null>) => (
  <div className={'rounded-md border px-3 py-2'}>
    {data?.city ?? '?'}: {data?.temp ?? '–'} °C
  </div>
)

// defined once, outside the component: a new object on every render re-renders all messages
const widgets = { 'acme.weather': WeatherWidget }

<ChatProvider backend={backend} widgets={widgets}>…</ChatProvider>
```

A widget gets `data` (typed by you, but not validated: it is whatever the
server sent, or `null`), the whole `part` (`name`, `heading`, `text`) and the
`message` it belongs to. `useChatWidgets()` returns the provider's map.

### As a built-in

1. Add `parts/widgets/<name>.tsx` exporting `<Name>Widget`. Start the file
   with a doc comment naming the widget and its `data` shape, like the others.
2. Register it in `parts/widgets/index.ts`: import, export, and an entry in
   `defaultWidgets` (`'geenii.<name>': <Name>Widget`).
3. Add a sample to `sampleWidgetMessages()` in `backends/echo-examples.ts`,
   so `/widgets` shows it.
4. Add it to the [widget reference](../developer-guide/widgets.md#built-in-widgets).

Conventions the built-ins follow:

- **Be defensive about `data`.** Check arrays with `Array.isArray`, give every
  field a default, and render an empty or "invalid" state instead of throwing.
  The error boundary is a safety net, not the plan: it replaces the whole
  widget with its fallback.
- **No new dependencies.** Plain React, Tailwind, SVG/canvas, lucide icons and
  the shadcn components in `components/ui/`.
- **Use theme tokens** (`text-muted-foreground`, `bg-muted`, `border`,
  `text-destructive`, `--chart-*`) so the widget works in light and dark mode.
  The easter eggs' fixed retro colors are the exception.
- **Keep it bounded.** Long content scrolls inside the widget (`max-h-96
  overflow-auto`) rather than growing the chat.
- **Clean up.** Clear timers and cancel animation frames and requests on
  unmount. Shared helpers: `useNow` (1 s clock), `useReducedMotion`,
  `CopyButton`, `safeUrl` (http(s)-only url check), `useChatReply` (send a
  reply, busy and answered state).
- **Nothing happens without a click.** Widgets that load remote content or
  send requests wait for the user unless the sender opts in (`trusted`).

## Trying them out

The offline echo backend (`backends/echo-backend.ts`) sends widgets as system
messages:

- `/widgets` streams one sample per built-in widget, plus an unknown widget
  that shows its fallback text, grouped like the
  [reference](../developer-guide/widgets.md#built-in-widgets). Each group
  starts with a small system text message naming the group and its widgets.
  `/example` includes them too.
- Hidden commands, not listed in the command menu: `/matrix`, `/boot`
  (terminal), `/snake`, `/fortune`, `/dice`, and `/crash` (an
  error-boundary test widget that crashes after 3 s).

The samples are in `sampleWidgetMessages()` (built with a `group(title, …)`
helper that adds the separator) and `sampleEasterEggs()` in
`backends/echo-examples.ts`. The `geenii.iframe` and `geenii.postbutton`
samples need network access (wikipedia.org, example.com, httpbin.org).
