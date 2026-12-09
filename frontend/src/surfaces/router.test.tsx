import { render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { describe, expect, it } from 'vitest';

import { SurfaceRouter } from './router';

function LocationEcho() {
  const location = useLocation();
  return <div data-testid="location-echo">{`${location.pathname}${location.search}`}</div>;
}

describe('SurfaceRouter (9.4)', () => {
  it('redirects legacy /tools route to /settings?section=tools', async () => {
    render(
      <MemoryRouter initialEntries={['/workspaces/ws-1/projects/p-1/tools']}>
        <Routes>
          <Route
            path="/workspaces/:workspaceId/projects/:projectId/*"
            element={
              <>
                <LocationEcho />
                <SurfaceRouter />
              </>
            }
          />
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByTestId('location-echo')).toHaveTextContent(
      '/workspaces/ws-1/projects/p-1/settings?section=tools',
    );
  });
});
