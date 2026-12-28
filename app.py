"""Streamlit views for the offline capture and the near-live SQLite feed."""
from contextlib import closing
from datetime import datetime, timedelta, timezone

import altair as alt
import streamlit as st

import riverwatch as r

DB = r.HERE / 'riverwatch.db'
SAMPLE = r.HERE / 'sample' / 'ea-river-stage.json'
st.set_page_config(page_title='England river level monitor', page_icon='💧', layout='wide')
st.title('England river level monitor')
st.write('Four Environment Agency gauges. Explore the readings and check how recently each station reported.')
st.warning('Data monitoring demo, not a flood warning service. For current risk, use the [official flood warnings service](https://check-for-flooding.service.gov.uk/).')

with st.sidebar:
    st.header('Data and chart')
    mode = st.radio('Source', ['Recorded sample', 'Live feed cache'])
    names = {g.name: g for g in r.GAUGES}
    gauge = names[st.selectbox('Gauge', list(names))]
    hours = st.selectbox('Chart window (hours)', [12, 24, 48], index=1)
    if mode == 'Live feed cache':
        if st.button('Fetch from the Environment Agency', type='primary'):
            with st.spinner('Fetching recent readings for four gauges…'), closing(r.connection(DB)) as db:
                st.session_state['last_refresh'] = r.refresh(db)
        if 'last_refresh' in st.session_state:
            results = st.session_state['last_refresh']
            if any(item[3] != 'ok' for item in results):
                st.warning('Some feeds failed. Existing readings were kept. See Feed checks below.')
        st.caption('Manual fetch. Readings and fetch times are stored separately.')
    else:
        st.caption('Recorded sample opens without network access. It is not current.')

if mode == 'Recorded sample':
    as_of, overview, snapshot_series = r.snapshot(SAMPLE)
    start = r.iso(as_of - timedelta(hours=hours))
    rows = [(ts, v) for ts, v in snapshot_series[gauge.measure] if ts >= start]
    scale_file = SAMPLE.parent / 'ea-stage-scales.json'
    scales = r.load_scales(scale_file) if scale_file.exists() else {}
    st.info(f'Recorded sample • captured {r.iso(as_of)} • freshness shown at capture time')
else:
    as_of = datetime.now(timezone.utc)
    with closing(r.connection(DB)) as db:
        overview = r.report(db, as_of)
        rows = r.series(db, gauge, as_of, hours)
        scales = {g.measure: r.read_scale(db, g) for g in r.GAUGES}
    st.info(f'Live feed cache • as of {r.iso(as_of)} • click Fetch to refresh from source')

st.subheader('Gauge readings')
keys = ('Gauge', 'River', 'Latest UTC', 'Level (mASD)', 'Age (hours)', 'Data age')
table = []
for item, row in zip(r.GAUGES, overview):
    context = r.scale_context(row['Level (mASD)'], scales.get(item.measure))
    table.append({**{k: row[k] for k in keys}, 'vs typical range': context['range_status']})
st.dataframe(table, hide_index=True, width='stretch',
             column_config={'Level (mASD)': st.column_config.NumberColumn(format='%.3f'),
                            'Age (hours)': st.column_config.NumberColumn(format='%.2f')})
st.caption('Delayed = latest reading is at least 18 hours old. This is a data freshness flag, not a flood risk rating.')

st.subheader(f'{gauge.name} · {gauge.river}')
if rows:
    points = list(r.segmented(rows))
    chart = alt.Chart(alt.Data(values=points)).mark_line(color='#0b7180', point=alt.OverlayMarkDef(size=15)).encode(
        x=alt.X('observed_at:T', title='Observation time (UTC)', scale=alt.Scale(type='utc'),
                axis=alt.Axis(format='%d %b %H:%M', labelOverlap='greedy', labelFlush=True, tickCount=7)),
        y=alt.Y('level_mASD:Q', title='River stage (mASD)', scale=alt.Scale(zero=False)),
        detail='segment:N',
        tooltip=[alt.Tooltip('observed_at:N', title='Observed (UTC)'),
                 alt.Tooltip('level_mASD:Q', title='Stage (mASD)', format='.3f')],
    ).properties(height=300)
    scale = scales.get(gauge.measure)
    levels = [point['level_mASD'] for point in points]
    note = band_note = ''
    if scale and scale.get('typical_low') is not None:
        low, high = scale['typical_low'], scale['typical_high']
        latest = levels[-1]
        if latest < low:
            note = f' Typical range for this gauge is {low:.3f} to {high:.3f} mASD; the latest reading is {low - latest:.3f} m below it.'
        elif latest > high:
            note = f' Typical range for this gauge is {low:.3f} to {high:.3f} mASD; the latest reading is {latest - high:.3f} m above it.'
        else:
            note = f' Typical range for this gauge is {low:.3f} to {high:.3f} mASD; the latest reading is inside it.'
        if low <= max(levels) and high >= min(levels):
            band = alt.Chart(alt.Data(values=[{'low': low, 'high': high}])
                             ).mark_rect(color='#f0a202', opacity=0.18).encode(
                y=alt.Y('low:Q'), y2='high:Q')
            chart = band + chart
            band_note = ' The shaded band is the station’s published typical range, not a flood warning threshold.'
    st.altair_chart(chart, width='stretch')
    st.caption(f'{len(rows)} readings in this window. The line breaks where a 15-minute reading is missing. Heights are relative to this gauge’s local datum.' + band_note + note)
    st.download_button('Download readings CSV', data=r.series_csv(gauge, rows),
                       file_name=f'{gauge.reference}-{hours}h.csv', mime='text/csv')
else:
    st.info('No observations in this window. Try a longer window or fetch readings in live mode.')

with st.expander('Feed checks'):
    st.dataframe([{k: row[k] for k in ('Gauge', 'Last check UTC', 'Feed check', 'Rows skipped')} for row in overview],
                 hide_index=True, width='stretch')
    st.caption('Feed errors and data age are separate. A network error does not erase the last good observation.')

st.caption(r.ATTRIBUTION)
