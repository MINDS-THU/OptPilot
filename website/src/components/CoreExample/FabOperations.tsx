import {translate} from '@docusaurus/Translate';

// Front views of the equipment above each decision column. Labels stay in the DOM.
export function fabOperations() {
  return {
    dispatch: {
      name: translate({id: 'fab.tool', message: 'Tool assignment'}),
      short: translate({id: 'fab.tool.short', message: 'Tool'}),
      icon: (
        <g>
          <path d="M6 48h68M12 46V15l5-6h47l4 6v31M12 15h56M19 9V5h20v4M25 5V2h8v3M55 9V3h4v6" />
          <path fill="var(--wash)" d="M16 19h28v14H16zM48 19h15v9H48z" />
          <path d="M53 23h6m-7 10h7m-7 5h7M46 15v31M12 36h34M68 24h5v13h-5" />
          {[17, 33].map(x => <path key={x} fill="var(--tint)"
            d={`M${x} 44V30h2v-3h7v3h2v14z m2-11h7m-7 4h7m-7 4h7`} />)}
        </g>
      ),
    },
    assign_oht: {
      name: translate({id: 'fab.vehicle', message: 'Vehicle dispatch'}),
      short: translate({id: 'fab.vehicle.short', message: 'OHT'}),
      icon: (
        <g>
          <path d="M5 7h70v4H5zM14 7V2m52 5V2M30 7V4h20v3M21 11v6h39v-6M27 11v6m26-6v6" />
          <path fill="var(--wash)" d="M16 24l6-7h36l6 7v17l-5 4H21l-5-4z" />
          <path d="M16 25h48m-44-4h40M25 25v20m30-20v20M20 30v5m40-5v5M28 45v-6m24 6v-6" />
          <path fill="var(--tint)" d="M31 48V32h3v-3h12v3h3v16z" />
          <path d="M35 36h10m-10 4h10m-10 4h10" />
        </g>
      ),
    },
    select_stocker: {
      name: translate({id: 'fab.storage', message: 'Stocker selection'}),
      short: translate({id: 'fab.storage.short', message: 'Store'}),
      icon: (
        <g>
          <path d="M5 48h70M11 48V8h58v40M9 8V4h62v4zM15 48V12h50v36M34 12v36m12-36v36M15 24h19M15 36h19m12-12h19M46 36h19" />
          <path d="M39 12v16m3-16v16m-3 6v14m3-14v14M36 28h8v6h-8z" />
          {[[19, 16], [19, 28], [50, 16], [50, 40]].map(([x, y]) =>
            <path key={x + '-' + y} fill="var(--tint)" d={`M${x} ${y}h11v8h-11z m3 3h5`} />)}
        </g>
      ),
    },
    pair_furnace: {
      name: translate({id: 'fab.furnace', message: 'Furnace batching'}),
      short: translate({id: 'fab.furnace.short', message: 'Batch'}),
      icon: (
        <g>
          <path d="M6 48h68M14 48V9h52v39M12 5h56v4H12zM14 37h52M48 9v39M19 42h24m9 0h9" />
          <path fill="var(--wash)" d="M21 34V17a5 5 0 0 1 5-5h10a5 5 0 0 1 5 5v17zM52 14h10v7H52z" />
          <path fill="var(--tint)" d="M26 34V18h10v16z" />
          <path d="M24 22h14m-14 4h14m-14 4h14M54 26h1m5 0h1m-7 5h1m5 0h1" />
        </g>
      ),
    },
  };
}
