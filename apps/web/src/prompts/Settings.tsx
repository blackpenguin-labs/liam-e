// i18n-exempt: route paths and CSS classes.
import { Link, Navigate, Outlet, useLocation, useNavigate } from '@tanstack/react-router'
import { Button, Icon } from '../ds'
import { useI18n } from '../i18n/I18n'
import { settingsGroups, settingsLocation } from '../settings/sections'
import { SettingsSaveBar, SettingsSaveProvider } from '../settings/SettingsSave'
import { useBreakpoint } from '../shell/useBreakpoint'
import '../settings/settings.css'
import './prompts.css'

export { settingsSections } from '../settings/sections'

// Below 1024 px `/settings` lists the areas in groups and an area opens on its own with „Zurück“
// (in the phone header, on the page on tablets). From 1024 px a settings column sits beside the
// area's pane; the current area is marked quietly so the filled sidebar entry stays the only fill.
export function Settings() {
  const { texts } = useI18n()
  const breakpoint = useBreakpoint()
  const split = breakpoint === 'desktop' || breakpoint === 'wide'
  const path = useLocation({ select: location => location.pathname })
  const location = settingsLocation(path, texts)
  const navigate = useNavigate()
  const pane = <div className="le-settings-pane"><Outlet /><SettingsSaveBar /></div>
  return <SettingsSaveProvider><section className={`le-settings${split ? ' le-settings--split' : ''}`}>
    {split ? <>
      <nav className="le-settings-nav" aria-label={texts.prompts.settings}>
        <h1 className="title">{texts.prompts.settings}</h1>
        {settingsGroups(texts).map(group => <div key={group.id} className="le-settings-nav-group">
          <h2 className="caption">{group.label}</h2>
          <ul>{group.items.map(item => <li key={item.id}>
            <Link to={item.to} className="le-settings-link" activeProps={{}} aria-current={location?.item.id === item.id ? 'page' : undefined}><Icon name={item.icon} />{item.label}</Link>
          </li>)}</ul>
        </div>)}
      </nav>
      {pane}
    </> : <>
      <div className="le-settings-head">
        {breakpoint === 'tablet' && location && <Button variant="ghost" icon="arrow-left" onClick={() => { void navigate({ to: location.back }) }}>{texts.settingsNav.back}</Button>}
        <h1 className={breakpoint === 'mobile' ? 'le-sr' : 'title'}>{location?.item.label ?? texts.prompts.settings}</h1>
      </div>
      {pane}
    </>}
  </section></SettingsSaveProvider>
}

/** `/settings`: the grouped list on phones and tablets; on desktop the first area opens in the pane. */
export function SettingsIndex() {
  const breakpoint = useBreakpoint()
  if (breakpoint === 'desktop' || breakpoint === 'wide') return <Navigate to="/settings/language" replace />
  return <SettingsOverview />
}

export function SettingsOverview() {
  const { texts } = useI18n()
  return <div className="le-settings-overview">
    {settingsGroups(texts).map(group => <section key={group.id} aria-labelledby={`le-settings-group-${group.id}`}>
      <h2 id={`le-settings-group-${group.id}`} className="caption le-settings-group-title">{group.label}</h2>
      <ul className="le-settings-list">{group.items.map(item => <li key={item.id}>
        <Link to={item.to} className="le-settings-row" activeProps={{}}>
          <Icon name={item.icon} />
          <span className="le-settings-row-text"><span className="le-settings-row-name">{item.label}</span><span className="le-settings-row-description">{item.description}</span></span>
          <Icon name="chevron-right" />
        </Link>
      </li>)}</ul>
    </section>)}
  </div>
}
