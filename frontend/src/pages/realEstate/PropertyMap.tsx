import "leaflet/dist/leaflet.css";

import { circleMarker, control, map as leafletMap, tileLayer } from "leaflet";
import { useEffect, useRef } from "react";

import { token } from "../../theme/theme";

const TILES = "https://tile.openstreetmap.org/{z}/{x}/{y}.png";
const OSM =
  '<a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noreferrer">OpenStreetMap</a>';
const ZOOM = 16;

/**
 * OpenStreetMap's tiles around one point (Leaflet). Loaded with `lazy`: only a property with a
 * checked address needs the library. Its own direction stays left to right on a Hebrew page.
 */
export default function PropertyMap({
  latitude,
  longitude,
  label,
  zoomIn,
  zoomOut,
  credit,
}: {
  latitude: number;
  longitude: number;
  label: string;
  zoomIn: string;
  zoomOut: string;
  /** The map's credit, in which the name OpenStreetMap becomes the link its licence asks for. */
  credit: string;
}) {
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!box.current) return;
    const map = leafletMap(box.current, {
      center: [latitude, longitude],
      zoom: ZOOM,
      zoomControl: false,
      // Scrolling the page past the map must not move or zoom it.
      scrollWheelZoom: false,
      dragging: !window.matchMedia("(pointer: coarse)").matches,
    });
    map.attributionControl.setPrefix(false);
    control.zoom({ zoomInTitle: zoomIn, zoomOutTitle: zoomOut }).addTo(map);
    tileLayer(TILES, {
      maxZoom: 19,
      // The map is left to right, so a Hebrew credit needs its own direction to read in order.
      attribution: `<bdi dir="auto">${credit.replace("OpenStreetMap", OSM)}</bdi>`,
      // tik's own policy sends no referrer to other sites, and OpenStreetMap asks for one: these
      // images alone carry the site's address, without the page's.
      referrerPolicy: "strict-origin-when-cross-origin",
    }).addTo(map);
    circleMarker([latitude, longitude], {
      radius: 9,
      weight: 3,
      color: token("accent"),
      fillColor: token("accent"),
      fillOpacity: 0.35,
      interactive: false,
    }).addTo(map);
    return () => {
      map.remove();
    };
  }, [latitude, longitude, zoomIn, zoomOut, credit]);
  return (
    <div
      ref={box}
      dir="ltr"
      role="region"
      aria-label={label}
      data-fb="property-map"
      style={{ height: "100%", borderRadius: 12, isolation: "isolate" }}
    />
  );
}
