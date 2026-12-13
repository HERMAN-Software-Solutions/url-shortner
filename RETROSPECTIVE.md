# Retrospective

I had built APIs before this internship. Over ten weeks I took that further and built a complete URL shortener with authentication, caching, a background worker, rate limiting, Docker, and a 42-test suite.

## The hardest bug
After I deployed to Render, `POST /auth/register` returned a 500 error on the live site, even though everything worked on my laptop and all my tests passed.

I read the deployment logs instead of guessing. They said `relation "users" does not exist`: the database was reachable, but the tables had never been created. On my laptop I had created them by running `alembic upgrade head` by hand, so I never noticed that the deployed container did not run migrations. The fix was to make the container run `alembic upgrade head` before starting the server, so every deploy creates or updates the tables on its own.

What I learned: "it works on my machine" usually means my machine has something the server does not. Setup steps must be part of the deployment, not things I remember to do. And the logs usually name the problem directly.

## What I am most proud of
The click pipeline. A redirect does not wait for the database: it pushes a small event to a Redis queue and returns the 302 immediately. A separate worker saves the events in batches. What I am proudest of is that I designed it for failure, not only for the happy path. If Redis is down, the redirect writes the click directly. If Postgres is down, the worker puts the events back. Broken events are dropped so they cannot block the queue. I wrote tests for each of these cases, using a fake Redis, so I can prove they work.

## If I had to start over
- **Make my laptop match production from day one.** I would set up Docker Compose and migrations in week 1, not week 4, so I would have found the migration problem earlier.
- **Pick a permanent database from the start.** My first deployment used a free database that can expire, and it caused outages that had nothing to do with my code.
- **Write tests together with each endpoint**, and make smaller commits.
- **Handle secrets more carefully.** A connection string with a password must stay in `.env` or a secrets manager. I learned that if one is pasted anywhere else, it must be treated as exposed and replaced.
- **Read errors from the bottom up and ask what the message literally says** before changing code. Several of my problems were a wrong file name or a missing line, not complicated bugs.